#ifndef IRECONSTRUCTIONSERVICEMOCK_H
#define IRECONSTRUCTIONSERVICEMOCK_H

#include "include/IReconstructionService.h"

/**
 * @brief Mock implementation of IReconstructionService for architecture boundary tests.
 * Does not require gmock — proves plugin can depend only on interface.
 */
class MockReconstructionService : public IReconstructionService {
public:
    MockReconstructionService() = default;
    void setImages(const QStringList& paths) override { images = paths; }
    bool loadCameraParams(const QString&) override { return true; }
    void configure(int, int, bool) override {}
    bool reconstruct() override { return acceptsRun; }
    bool isRunning() const override { return false; }
    void stopReconstruction() override {}
    QStringList getImageList() const override { return images; }
    std::shared_ptr<const PointCloudSnapshot> pointCloudSnapshot() const override { return snapshot; }
    size_t pointCount() const override { return snapshot->points.size(); }
    bool hasResult() const override { return false; }
    void processPointCloud() override {}

    bool acceptsRun = true;
    QStringList images;
    std::shared_ptr<PointCloudSnapshot> snapshot = std::make_shared<PointCloudSnapshot>();
};

#endif
