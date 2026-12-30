#include "ChatBotDockWidget.h"
#include "AgentTaskProgressWidget.h"
#include "AppConstants.h"
#include "IAuthService.h"
#include "IUserPreferences.h"
#include "IShellService.h"
#include "IconFactory.h"
#include <QVBoxLayout>
#include <QPainter>
#include <QMenu>
#include <QKeyEvent>
#include <QScrollBar>
#include <QTextDocument>
#include <QAbstractTextDocumentLayout>

namespace {
class ModelSelector final : public QComboBox {
public:
    using QComboBox::QComboBox;

protected:
    void paintEvent(QPaintEvent *event) override {
        QComboBox::paintEvent(event);
        QPainter painter(this);
        painter.setRenderHint(QPainter::Antialiasing);
        painter.setPen(QPen(QColor("#c7d2df"), 1.6, Qt::SolidLine, Qt::RoundCap, Qt::RoundJoin));
        painter.translate(width() - 15, height() / 2);
        painter.drawPolyline(QPolygonF{{-4, -2}, {0, 2}, {4, -2}});
    }
};
} // namespace


ChatBotDockWidget::ChatBotDockWidget(IAppContext* ctx, QObject* parent)
    : QObject(parent), m_ctx(ctx)
{
    m_dockWidget = new QDockWidget(m_ctx->translate("ai.dock_title"), m_ctx->shell()->dialogParent());
    m_dockWidget->setMinimumWidth(340);
    QWidget* emptyTitle = new QWidget();
    emptyTitle->setFixedHeight(0);
    m_dockWidget->setTitleBarWidget(emptyTitle); // Hide native title bar to use custom one below

    QWidget     *dw = new QWidget(m_dockWidget);
    dw->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);
    QVBoxLayout *dl = new QVBoxLayout(dw);
    dl->setContentsMargins(0, 0, 0, 0);
    dl->setSpacing(0);

    dw->setObjectName("agentWorkspace");
    dw->setStyleSheet(QStringLiteral(R"(
        #agentWorkspace, #mainContainer, #modernTitleBar { background:#121821; }
        #sessionPanel, #sessionList { background:#0c1015; color:#c7d2df; border:0; }
        #sessionList::item { padding:9px 6px; margin:2px 5px; border-radius:7px; }
        #sessionList::item:selected { background:#193633; color:#6de2bf; }
        #sessionList::item:hover, QToolButton:hover { background:#263241; }
        #chatHistory { background:#121821; color:#edf2f7; border:0; padding:6px;
                       font:15px "Segoe UI"; selection-background-color:#246353; }
        QComboBox, #agentComposer { background:#1b2430; border:1px solid #303a46;
                                   border-radius:10px; padding:7px; color:#edf2f7; }
        QComboBox::drop-down { width:28px; border:0; }
        QComboBox::down-arrow { image:none; width:0; height:0; }
        QComboBox:focus, #agentComposer:focus { border-color:#6de2bf; }
        QPushButton#primary { background:#6de2bf; color:#09241e; padding:8px;
                              border-radius:10px; font-weight:600; }
        QPushButton#primary:hover { background:#95efd5; }
        QToolButton#modernControlBtn { color:#c7d2df; border:0; padding:5px; }
        QScrollBar:vertical { width:7px; background:transparent; }
        QScrollBar::handle:vertical { background:#435366; border-radius:3px; min-height:24px; }
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
    )"));
    dl->addWidget(createTopBar(dw));

    m_chatSplitter = new QSplitter(Qt::Horizontal, dw);
    m_chatSplitter->setHandleWidth(8);
    m_chatSplitter->setChildrenCollapsible(true);
    m_chatSplitter->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);

    m_historyHost = new QWidget(m_chatSplitter);
    auto *hostLayout = new QVBoxLayout(m_historyHost);
    hostLayout->setContentsMargins(0, 0, 0, 0);
    m_chatSplitter->addWidget(m_historyHost);
    m_historyHost->hide();
    m_drawer = new QWidget(m_chatSplitter->parentWidget());
    auto *drawerLayout = new QVBoxLayout(m_drawer);
    drawerLayout->setContentsMargins(0, 0, 0, 0);
    drawerLayout->addWidget(createSessionPanel(m_drawer));
    m_drawer->hide();
    m_chatSplitter->addWidget(createChatArea(m_chatSplitter));
    m_chatSplitter->setCollapsible(0, true);
    m_chatSplitter->setCollapsible(1, false);

    m_chatSplitter->setSizes({200, 10000});
    m_chatSplitter->setStretchFactor(0, 0);
    m_chatSplitter->setStretchFactor(1, 1);

    dl->addWidget(m_chatSplitter, 1);

    m_chatSplitter->installEventFilter(this);
    m_dockWidget->setWidget(dw);
    m_ctx->shell()->addDockWidget(Qt::RightDockWidgetArea, m_dockWidget);
    m_dockWidget->hide();
}

QWidget* ChatBotDockWidget::createTopBar(QWidget* parent) {
    QWidget     *topBar = new QWidget(parent);
    topBar->setObjectName("modernTitleBar");
    QHBoxLayout *tl     = new QHBoxLayout(topBar);
    tl->setContentsMargins(8, 6, 8, 6);
    tl->setSpacing(6);
    topBar->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);

    m_btnToggleHistory = new QToolButton(topBar);
    m_btnToggleHistory->setText("☰");
    m_btnToggleHistory->setObjectName("modernControlBtn");
    tl->addWidget(m_btnToggleHistory);

    m_modelSelector = new ModelSelector(topBar);
    m_modelSelector->setSizeAdjustPolicy(QComboBox::AdjustToMinimumContentsLengthWithIcon);
    m_modelSelector->setMinimumContentsLength(5);
    m_modelSelector->setSizePolicy(QSizePolicy::Ignored, QSizePolicy::Fixed);
    connect(m_modelSelector, &QComboBox::currentIndexChanged, this, [this](int index) {
        m_modelSelector->setToolTip(AppConstants::AIAssistant::modelNames().value(index));
    });
    m_btnToggleHistory->setAccessibleName(m_ctx->translate("ai.recent"));
    for (const auto &model : AppConstants::AIAssistant::modelNames()) {
        m_modelSelector->addItem(model.section(" — ", 0, 0));
        m_modelSelector->setItemData(m_modelSelector->count() - 1, model, Qt::ToolTipRole);
    }
    
    // Load per-user model index
    int savedIdx = 0;
    if (auto *prefs = m_ctx->services()->get<IUserPreferences>()) {
        if (auto *auth = m_ctx->services()->get<IAuthService>()) {
            QString username = auth->currentUsername();
            savedIdx = prefs->getUserPref(username, "ai_model_index", "0").toInt();
        }
    }
    m_modelSelector->setCurrentIndex(savedIdx);
    tl->addWidget(m_modelSelector, 1);

    m_btnNewChat = new QPushButton(m_ctx->translate("ai.new_chat"), topBar);
    m_btnNewChat->setObjectName("primary");
    tl->addWidget(m_btnNewChat);

    return topBar;
}

QWidget* ChatBotDockWidget::createSessionPanel(QWidget* parent) {
    m_sessionPanel = new QWidget(parent);
    m_sessionPanel->setObjectName("sessionPanel");
    m_sessionPanel->setMinimumWidth(AppConstants::AIAssistant::SESSION_PANEL_MIN_WIDTH);
    m_sessionPanel->setMaximumWidth(AppConstants::AIAssistant::SESSION_PANEL_MAX_WIDTH);
    m_sessionPanel->setSizePolicy(QSizePolicy::Preferred, QSizePolicy::Expanding);
    QVBoxLayout *sl = new QVBoxLayout(m_sessionPanel);
    sl->setContentsMargins(0, 8, 0, 8);
    sl->setSpacing(2);

    m_sessLabel = new QLabel(m_ctx->translate("ai.recent"), m_sessionPanel);
    m_sessLabel->setStyleSheet("color:#888; font-size:12px; padding:4px 8px 8px 8px;");
    sl->addWidget(m_sessLabel);

    m_sessionListWidget = new QListWidget(m_sessionPanel);
    m_sessionListWidget->setObjectName("sessionList");
    m_sessionListWidget->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);
    m_sessionListWidget->setContextMenuPolicy(Qt::CustomContextMenu);
    m_sessionListWidget->setSelectionMode(QAbstractItemView::ExtendedSelection);  // Enable multi-select
    m_sessionListWidget->setHorizontalScrollBarPolicy(Qt::ScrollBarAlwaysOff);
    m_sessionListWidget->setTextElideMode(Qt::ElideRight);
    sl->addWidget(m_sessionListWidget, 1);
    
    return m_sessionPanel;
}

QWidget* ChatBotDockWidget::createChatArea(QWidget* parent) {
    QWidget     *chatArea = new QWidget(parent);
    chatArea->setObjectName("mainContainer");
    QVBoxLayout *cl       = new QVBoxLayout(chatArea);
    cl->setContentsMargins(0, 0, 0, 0);
    cl->setSpacing(0);
    chatArea->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);

    m_chatHistory = new QTextBrowser(chatArea);
    m_chatHistory->setObjectName("chatHistory");
    m_chatHistory->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Expanding);
    m_chatHistory->setOpenLinks(false);
    cl->addWidget(m_chatHistory, 1);

    m_taskProgressWidget = new AgentTaskProgressWidget(m_ctx, chatArea);
    cl->addWidget(m_taskProgressWidget, 0);
    auto *space = m_progressSpacer = new QWidget(chatArea);
    space->setObjectName("agentProgressSpacer");
    space->hide();
    cl->addWidget(space, 0);
    m_taskProgressWidget->installEventFilter(this);
    connect(m_chatHistory->document()->documentLayout(), &QAbstractTextDocumentLayout::documentSizeChanged,
            chatArea, [history = m_chatHistory, tasks = m_taskProgressWidget] {
        // The scrollbar can change line wrapping during documentSizeChanged.
        // Read the settled size instead of applying a stale nested signal.
        if (!tasks->isHidden())
            history->setMaximumHeight(qMax(96, qCeil(history->document()->size().height()) + 24));
    }, Qt::QueuedConnection);

    m_attachmentPreviewArea = new QWidget(chatArea);
    m_attachmentPreviewArea->setObjectName("attachmentArea");
    m_attachmentPreviewArea->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);
    m_attachmentLayout = new QHBoxLayout(m_attachmentPreviewArea);
    m_attachmentLayout->setContentsMargins(8, 8, 8, 8);
    m_attachmentLayout->setSpacing(8);
    m_attachmentLayout->setAlignment(Qt::AlignLeft);
    m_attachmentPreviewArea->hide();
    cl->addWidget(m_attachmentPreviewArea, 0);

    cl->addWidget(createInputRow(chatArea));
    
    return chatArea;
}

QWidget* ChatBotDockWidget::createInputRow(QWidget* parent) {
    QWidget     *inputRow = new QWidget(parent);
    inputRow->setObjectName("modernTitleBar");
    QHBoxLayout *il       = new QHBoxLayout(inputRow);
    inputRow->setSizePolicy(QSizePolicy::Expanding, QSizePolicy::Fixed);
    il->setContentsMargins(8, 6, 8, 6);
    il->setSpacing(6);

    m_btnAttach = new QToolButton(inputRow);
    m_btnAttach->setText("+");
    m_btnAttach->setToolTip(m_ctx->translate("ai.attach"));
    m_btnAttach->setFixedSize(40, 40);
    m_btnAttach->setObjectName("modernControlBtn");
    m_btnAttach->setPopupMode(QToolButton::InstantPopup);
    m_btnAttach->setStyleSheet("QToolButton::menu-indicator { image: none; }");

    QMenu *attachMenu = new QMenu(m_btnAttach);
    m_actAttachImage = attachMenu->addAction(
        IconFactory::createModern("🖼️", QColor("#3b82f6"), QColor("#1d4ed8")),
        m_ctx->translate("ai.attach_image"));
    m_actAttachFile  = attachMenu->addAction(
        IconFactory::createModern("📄", QColor("#a855f7"), QColor("#7e22ce")),
        m_ctx->translate("ai.attach_file"));
    m_btnAttach->setMenu(attachMenu);

    m_chatInput = new QPlainTextEdit(inputRow);
    m_chatInput->setObjectName("agentComposer");
    m_chatInput->setTabChangesFocus(true);
    m_chatInput->document()->setDocumentMargin(0);
    m_chatInput->installEventFilter(this);
    const auto resizeInput = [this] {
        const int lines = qBound(1, m_chatInput->document()->lineCount(), 5);
        m_chatInput->setVerticalScrollBarPolicy(m_chatInput->document()->lineCount() > 5
                                                ? Qt::ScrollBarAsNeeded : Qt::ScrollBarAlwaysOff);
        m_chatInput->setFixedHeight(24 + lines * m_chatInput->fontMetrics().lineSpacing());
    };
    connect(m_chatInput->document()->documentLayout(), &QAbstractTextDocumentLayout::documentSizeChanged,
            this, resizeInput);
    resizeInput();
    m_chatInput->setPlaceholderText(m_ctx->translate("ai.input_hint"));
    m_btnSendChat = new QPushButton("➤", inputRow);
    m_btnSendChat->setObjectName("primary");
    m_btnSendChat->setFixedSize(40, 40);
    setSendButtonStopping(false);

    m_btnToggleAgentMode = new QPushButton("🤖", inputRow);
    m_btnToggleAgentMode->setObjectName("modernControlBtn");
    m_btnToggleAgentMode->setFixedSize(40, 40);
    m_btnToggleAgentMode->setCheckable(true);
    m_btnToggleAgentMode->setChecked(true);
    m_btnToggleAgentMode->setToolTip(m_ctx->translate("ai.agent_mode"));

    il->addWidget(m_btnAttach);
    il->addWidget(m_btnToggleAgentMode);
    // Compatibility object only: Chat and Agent are now one unified mode.
    m_btnToggleAgentMode->hide();
    il->addWidget(m_chatInput);
    il->addWidget(m_btnSendChat);
    
    return inputRow;
}

void ChatBotDockWidget::setAgentModeActive(bool active) {
    if (!m_chatInput || !m_btnToggleAgentMode) return;
    m_chatInput->setPlaceholderText(active ? m_ctx->translate("ai.agent_input_hint")
                                           : m_ctx->translate("ai.input_hint"));
    m_btnToggleAgentMode->setToolTip(active ? m_ctx->translate("ai.agent_active_tooltip")
                                            : m_ctx->translate("ai.agent_mode"));
}

void ChatBotDockWidget::setSendButtonStopping(bool stopping) {
    if (!m_btnSendChat) return;
    m_btnSendChat->setText(stopping ? QStringLiteral("■") : QStringLiteral("➤"));
    m_btnSendChat->setToolTip(m_ctx->translate(stopping ? "ai.stop" : "ai.send"));
    m_btnSendChat->setAccessibleName(
        m_ctx->translate(stopping ? "ai.stop" : "ai.send"));
}

void ChatBotDockWidget::closeDrawer() {
    m_drawer->hide();
}

void ChatBotDockWidget::toggleHistory() {
    if (m_compact) {
        m_drawer->setVisible(m_drawer->isHidden());
        m_drawer->raise();
    } else {
        m_historyEnabled = m_historyHost->isHidden() || m_chatSplitter->sizes().value(0) == 0;
        m_historyHost->setVisible(m_historyEnabled);
        if (m_historyEnabled)
            m_chatSplitter->setSizes({220, m_chatSplitter->width() - 220});
    }
}

bool ChatBotDockWidget::eventFilter(QObject *watched, QEvent *event) {
    if (watched == m_taskProgressWidget && (event->type() == QEvent::Show || event->type() == QEvent::Hide)) {
        const bool active = !m_taskProgressWidget->isHidden();
        m_progressSpacer->setVisible(active);
        m_chatHistory->setMaximumHeight(active ? qMax(96, qCeil(m_chatHistory->document()->size().height()) + 24)
                                               : QWIDGETSIZE_MAX);
    }
    if (watched == m_chatInput && event->type() == QEvent::KeyPress) {
        const auto *key = static_cast<QKeyEvent *>(event);
        if ((key->key() == Qt::Key_Return || key->key() == Qt::Key_Enter)
                && !key->modifiers().testFlag(Qt::ShiftModifier)) {
            if (!key->isAutoRepeat()) emit submitRequested();
            return true;
        }
    }
    if (watched == m_chatSplitter && event->type() == QEvent::Resize) {
        const int width = m_chatSplitter->width();
        const bool compact = m_dockWidget->width() < 760;
        m_drawer->setGeometry(0, m_chatSplitter->y(), qMin(268, width - 40), m_chatSplitter->height());
        if (m_compact != compact) {
            m_compact = compact;
            closeDrawer();
            (compact ? m_drawer : m_historyHost)->layout()->addWidget(m_sessionPanel);
            m_sessionPanel->show();
            m_historyHost->setVisible(!compact && m_historyEnabled);
        }
        if (!compact && m_historyEnabled) {
            const int sidebar = m_dockWidget->width() < 1000 ? 188 : 244;
            m_chatSplitter->setSizes({sidebar, width - sidebar});
        }
    }
    return QObject::eventFilter(watched, event);
}
