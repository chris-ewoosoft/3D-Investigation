#ifndef CHAT_MESSAGE_RENDERER_H
#define CHAT_MESSAGE_RENDERER_H

#include <QString>
#include <QJsonArray>
#include <QList>
#include <QJsonObject>
#include <QSet>
#include "ChatMessage.h"
#include "IAppContext.h"

class QTextBrowser;

class ChatMessageRenderer {
public:
    static bool isViewerArtifact(const QString &id);
    static QString responseText(const ChatMessage &message);
    static void renderChatHistory(QTextBrowser* browser, IAppContext* ctx, const QList<ChatMessage>& history, bool isThinking, int thinkingInsertIndex = -1);
    static QString buildMessageHtml(const QString &role, const QString &content, const QJsonArray &attachments,
                                    const QString &timestamp, int index, IAppContext* ctx,
                                    const QSet<QString>& resolvedActions, int skipSteps = -1,
                                    bool groupHasCommittedFinalAnswer = false, bool expanded = false, bool livePlan = false,
                                    QVariantMap *actions = nullptr, const QVariantMap &artifacts = {});
};

#endif // CHAT_MESSAGE_RENDERER_H
