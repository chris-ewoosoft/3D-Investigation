#include "ViewerViewModel.h"
#include "ISceneService.h"
#include "IViewerService.h"
#include "ISettingsService.h"
#include "IShellService.h"
#include "../../utils/ModernMessageBox.h"
#include <QFileInfo>
#include <QDir>

ViewerViewModel::ViewerViewModel(IAppContext* ctx, QObject* parent)
    : QObject(parent), m_ctx(ctx) {}

bool ViewerViewModel::load2DImage(const QString& filePath) {
    if (filePath.isEmpty()) return false;

    emit loadingStarted(m_ctx->translate("viewer.loading_2d"));
    emit progressUpdated(10);

    m_ctx->settings()->setLastUsedPath("viewer_2d", QFileInfo(filePath).absolutePath());
    m_ctx->viewer()->setCurrent2DImagePath(filePath);
    m_ctx->scene()->resetToSingleRenderer();
    m_ctx->scene()->clear3DModel();
    m_ctx->scene()->clearPointCloud();
    m_ctx->scene()->clear2DTexture();
    m_ctx->viewer()->setAIMode(AIMode::None);

    emit progressUpdated(30);

    const bool loaded = m_ctx->scene()->showImage(filePath);
    if (loaded) {
        emit progressUpdated(70);
        m_ctx->scene()->resetCamera();
        m_ctx->scene()->render();

        QFileInfo fi(filePath);
        QDir dir = fi.dir();
        QStringList imageFileList = dir.entryList(QStringList() << "*.png" << "*.jpg" << "*.jpeg" << "*.bmp", QDir::Files, QDir::Name);
        int currentIndex = imageFileList.indexOf(fi.fileName());
        m_ctx->viewer()->setImageList(imageFileList, currentIndex);
    }

    if (!loaded) {
        m_ctx->viewer()->setCurrent2DImagePath("");
        m_ctx->viewer()->setImageList({}, -1);
    }
    emit showNavigationUI(loaded);
    emit loadingFinished();
    m_ctx->shell()->updateMenuStates();
    return loaded;
}

void ViewerViewModel::load3DModel(const QString& filePath) {
    if (filePath.isEmpty()) return;

    emit loadingStarted(m_ctx->translate("viewer.loading_3d"));
    emit progressUpdated(20);
    emit showNavigationUI(false);

    QFileInfo fi(filePath);
    m_ctx->settings()->setLastUsedPath("viewer_3d", fi.absolutePath());
    m_ctx->viewer()->setCurrent2DImagePath("");
    m_ctx->viewer()->setImageList(QStringList(), -1);

    emit progressUpdated(50);
    m_ctx->scene()->clear3DModel();
    m_ctx->scene()->clearPointCloud();
    m_ctx->scene()->clear2DTexture();
    m_ctx->scene()->resetToSingleRenderer();

    emit progressUpdated(75);
    // The scene loader selects the reader from the file extension.
    QString mtlPath = fi.path() + "/" + fi.completeBaseName() + ".mtl";
    m_ctx->scene()->loadOBJwithMTL(filePath, mtlPath);

    emit loadingFinished();
    m_ctx->shell()->updateMenuStates();
}

bool ViewerViewModel::loadDicom(const QString& directoryPath, bool interactive) {
    if (directoryPath.isEmpty()) return false;

    emit loadingStarted(m_ctx->translate("viewer.loading_dicom"));
    emit progressUpdated(20);
    emit showNavigationUI(false);

    m_ctx->settings()->setLastUsedPath("viewer_dicom", directoryPath);
    m_ctx->viewer()->setCurrent2DImagePath("");
    m_ctx->viewer()->setImageList(QStringList(), -1);

    emit progressUpdated(40);
    m_ctx->scene()->clear3DModel();
    m_ctx->scene()->clearPointCloud();
    m_ctx->scene()->clear2DTexture();
    m_ctx->scene()->resetToSingleRenderer();

    emit progressUpdated(60);
    // Delegate to ISceneService which owns the DICOM pipeline
    const bool dicomOk = m_ctx->scene()->onLoadDicom(directoryPath);
    if (!dicomOk && interactive) {
        ModernMessageBox::warning(m_ctx->shell()->dialogParent(),
                                 m_ctx->translate("dicom.load_err_title"),
                                 m_ctx->translate("dicom.load_err_msg"));
    }

    emit loadingFinished();
    m_ctx->shell()->updateMenuStates();
    return dicomOk;
}
