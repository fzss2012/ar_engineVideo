/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "image_utils.h"

#include <algorithm>
#include <cmath>
#include <cstring>

namespace ARCapture {
namespace {

// Contract section 6.3: measure the centre-ROI Laplacian variance on at most
// this many sample positions so one frame costs well under 2 ms.
constexpr int32_t kMaxQualitySamples = 200000;

inline uint8_t ClampByte(int value)
{
    if (value < 0) {
        return 0;
    }
    if (value > 255) {
        return 255;
    }
    return static_cast<uint8_t>(value);
}

// BT.601 limited range (Y: 16..235, UV: 16..240), identical to v1.1 so the
// decoded colours match previous captures and the writer's JPEG path.
inline void YuvToRgb(int y, int u, int v, uint8_t &r, uint8_t &g, uint8_t &b)
{
    const int c = std::max(0, y - 16);
    const int d = u - 128;
    const int e = v - 128;
    r = ClampByte((298 * c + 409 * e + 128) >> 8);
    g = ClampByte((298 * c - 100 * d - 208 * e + 128) >> 8);
    b = ClampByte((298 * c + 516 * d + 128) >> 8);
}

// Rec.601 luma used for packed RGB inputs (BT.601 limited range luma of the
// decoded RGB bytes, rounded to 8-bit units).
inline int LumaFromRgb(int r, int g, int b)
{
    return (77 * r + 150 * g + 29 * b + 128) >> 8;
}

// ---------------------------------------------------------------------------
// AR Engine plane access (AR thread only)
// ---------------------------------------------------------------------------

struct SourcePlane {
    const uint8_t *data = nullptr;
    int32_t length = 0;
    int32_t rowStride = 0;
    int32_t pixelStride = 0;
};

bool ReadSourcePlanes(const AREngine_ARSession *session, const AREngine_ARImage *image, int32_t planeCount,
                      std::vector<SourcePlane> &planes, std::string &error)
{
    planes.assign(static_cast<size_t>(planeCount), SourcePlane{});
    for (int32_t index = 0; index < planeCount; ++index) {
        SourcePlane &plane = planes[static_cast<size_t>(index)];
        if (HMS_AREngine_ARImage_GetPlaneData(session, image, index, &plane.data, &plane.length) != ARENGINE_SUCCESS ||
            plane.data == nullptr || plane.length <= 0) {
            error = "camera image plane " + std::to_string(index) + " is unavailable";
            return false;
        }
        int32_t rowStride = 0;
        int32_t pixelStride = 0;
        if (HMS_AREngine_ARImage_GetPlaneRowStride(session, image, index, &rowStride) != ARENGINE_SUCCESS ||
            HMS_AREngine_ARImage_GetPlanePixelStride(session, image, index, &pixelStride) != ARENGINE_SUCCESS ||
            rowStride <= 0 || pixelStride <= 0) {
            error = "unavailable camera plane stride";
            return false;
        }
        plane.pixelStride = pixelStride;
        plane.rowStride = rowStride;
    }
    return true;
}

// Copies `rows` rows of `rowBytes` bytes, dropping any row padding. A single
// resize + one memcpy per row keeps the AR thread copy cheap (contract
// section 6.1: no per-pixel work while copying).
bool CopyPackedRows(const uint8_t *source, int32_t sourceLength, int32_t sourceRowStride, int32_t rowBytes,
                    int32_t rows, std::vector<uint8_t> &destination, std::string &error, const char *what)
{
    if (source == nullptr || rowBytes <= 0 || rows <= 0) {
        error = std::string(what) + " is empty";
        return false;
    }
    if (sourceRowStride <= 0) {
        sourceRowStride = rowBytes;
    }
    if (sourceRowStride < rowBytes) {
        error = std::string(what) + " row stride is smaller than the row size";
        return false;
    }
    if (sourceLength > 0) {
        const int64_t required = static_cast<int64_t>(rows - 1) * sourceRowStride + rowBytes;
        if (static_cast<int64_t>(sourceLength) < required) {
            error = std::string(what) + " is shorter than its declared size";
            return false;
        }
    }
    destination.resize(static_cast<size_t>(rowBytes) * static_cast<size_t>(rows));
    if (sourceRowStride == rowBytes) {
        std::memcpy(destination.data(), source, destination.size());
        return true;
    }
    for (int32_t row = 0; row < rows; ++row) {
        std::memcpy(destination.data() + static_cast<size_t>(row) * static_cast<size_t>(rowBytes),
                    source + static_cast<size_t>(row) * static_cast<size_t>(sourceRowStride),
                    static_cast<size_t>(rowBytes));
    }
    return true;
}

// Read each SDK plane independently. U and V views may alias one buffer
// or have distinct padding. Neither case permits reading past a view's end.
bool PlaneFits(int32_t w, int32_t h, int32_t row, int32_t pixel, int32_t sampleBytes, int32_t length)
{
    if (w <= 0 || h <= 0 || pixel < sampleBytes || row <= 0) {
        return false;
    }
    const int64_t end = int64_t(w - 1) * pixel + sampleBytes;
    return row >= end && int64_t(h - 1) * row + end <= length;
}

bool CopyYuv420CameraImage(const std::vector<SourcePlane> &source, int32_t width, int32_t height,
                           RawImage &out, std::string &error)
{
    if (source.size() != 3 || source[0].pixelStride != 1) {
        error = "YUV_420_888 requires identified Y, U and V planes";
        return false;
    }
    out.planes.resize(3);
    for (size_t planeIndex = 0; planeIndex < 3; ++planeIndex) {
        const auto &src = source[planeIndex];
        auto &dst = out.planes[planeIndex];
        const int w = dst.width = planeIndex ? (width + 1) / 2 : width;
        const int h = dst.height = planeIndex ? (height + 1) / 2 : height;
        dst.pixelStride = 1;
        if (!PlaneFits(w, h, src.rowStride, src.pixelStride, 1, src.length)) {
            error = "invalid stride or length of YUV plane " + std::to_string(planeIndex);
            return false;
        }
        if (src.pixelStride == 1) {
            if (!CopyPackedRows(src.data, src.length, src.rowStride, w, h, dst.data, error, "YUV plane")) {
                return false;
            }
        } else {
            dst.data.resize(size_t(w) * h);
            for (int y = 0; y < h; ++y) {
                const auto *row = src.data + size_t(y) * src.rowStride;
                auto *dest = dst.data.data() + size_t(y) * w;
                for (int x = 0; x < w; ++x) {
                    dest[x] = row[size_t(x) * src.pixelStride];
                }
            }
        }
    }
    out.format = ImageFormat::kYuv420Planar;
    return true;
}

bool ResolveLumaPlane(const RawImage &image, const uint8_t **data, int32_t &rowStride, std::string &error)
{
    if (image.planes.empty()) {
        error = "raw image has no luma plane";
        return false;
    }
    const ImagePlane &plane = image.planes[0];
    if (plane.pixelStride != 1) {
        error = "luma plane must have a pixel stride of 1";
        return false;
    }
    if (plane.width < image.width || plane.height < image.height) {
        error = "luma plane is smaller than the image";
        return false;
    }
    rowStride = plane.width;
    if (plane.data.size() < static_cast<size_t>(rowStride) * static_cast<size_t>(image.height)) {
        error = "luma plane data is too small";
        return false;
    }
    *data = plane.data.data();
    return true;
}

bool DecodeYuv420SemiPlanar(const RawImage &image, bool nv21, RgbImage &out, std::string &error)
{
    if (image.planes.size() < 2) {
        error = "semi-planar YUV image needs two planes";
        return false;
    }
    const uint8_t *lumaData = nullptr;
    int32_t lumaStride = 0;
    if (!ResolveLumaPlane(image, &lumaData, lumaStride, error)) {
        return false;
    }
    const int32_t width = image.width;
    const int32_t height = image.height;
    const int32_t chromaWidth = (width + 1) / 2;
    const int32_t chromaHeight = (height + 1) / 2;
    const ImagePlane &chromaPlane = image.planes[1];
    if (chromaPlane.pixelStride < 2) {
        error = "chroma plane is not interleaved";
        return false;
    }
    if (chromaPlane.width < chromaWidth || chromaPlane.height < chromaHeight) {
        error = "chroma plane is smaller than the image";
        return false;
    }
    const int32_t chromaStride = chromaPlane.width * chromaPlane.pixelStride;
    if (chromaPlane.data.size() < static_cast<size_t>(chromaStride) * static_cast<size_t>(chromaHeight)) {
        error = "chroma plane data is too small";
        return false;
    }
    const uint8_t *chromaData = chromaPlane.data.data();

    out.width = width;
    out.height = height;
    out.rgb.resize(static_cast<size_t>(width) * static_cast<size_t>(height) * 3);
    const size_t dstStride = static_cast<size_t>(width) * 3;
    for (int32_t y = 0; y < height; ++y) {
        const uint8_t *lumaRow = lumaData + static_cast<size_t>(y) * static_cast<size_t>(lumaStride);
        const uint8_t *chromaRow = chromaData + static_cast<size_t>(y / 2) * static_cast<size_t>(chromaStride);
        uint8_t *dst = out.rgb.data() + static_cast<size_t>(y) * dstStride;
        int32_t x = 0;
        for (; x + 1 < width; x += 2) {
            const int u = nv21 ? chromaRow[1] : chromaRow[0];
            const int v = nv21 ? chromaRow[0] : chromaRow[1];
            YuvToRgb(lumaRow[x], u, v, dst[0], dst[1], dst[2]);
            YuvToRgb(lumaRow[x + 1], u, v, dst[3], dst[4], dst[5]);
            chromaRow += chromaPlane.pixelStride;
            dst += 6;
        }
        if (x < width) {
            const int u = nv21 ? chromaRow[1] : chromaRow[0];
            const int v = nv21 ? chromaRow[0] : chromaRow[1];
            YuvToRgb(lumaRow[x], u, v, dst[0], dst[1], dst[2]);
        }
    }
    return true;
}

bool DecodeYuv420Planar(const RawImage &image, RgbImage &out, std::string &error)
{
    if (image.planes.size() < 3) {
        error = "planar YUV image needs three planes";
        return false;
    }
    const uint8_t *lumaData = nullptr;
    int32_t lumaStride = 0;
    if (!ResolveLumaPlane(image, &lumaData, lumaStride, error)) {
        return false;
    }
    const int32_t width = image.width;
    const int32_t height = image.height;
    const int32_t chromaWidth = (width + 1) / 2;
    const int32_t chromaHeight = (height + 1) / 2;
    const ImagePlane &uPlane = image.planes[1];
    const ImagePlane &vPlane = image.planes[2];
    if (uPlane.pixelStride != 1 || vPlane.pixelStride != 1) {
        error = "planar chroma planes must have a pixel stride of 1";
        return false;
    }
    if (uPlane.width < chromaWidth || uPlane.height < chromaHeight || vPlane.width < chromaWidth ||
        vPlane.height < chromaHeight) {
        error = "chroma plane is smaller than the image";
        return false;
    }
    const int32_t uStride = uPlane.width;
    const int32_t vStride = vPlane.width;
    if (uPlane.data.size() < static_cast<size_t>(uStride) * static_cast<size_t>(chromaHeight) ||
        vPlane.data.size() < static_cast<size_t>(vStride) * static_cast<size_t>(chromaHeight)) {
        error = "chroma plane data is too small";
        return false;
    }
    const uint8_t *uData = uPlane.data.data();
    const uint8_t *vData = vPlane.data.data();

    out.width = width;
    out.height = height;
    out.rgb.resize(static_cast<size_t>(width) * static_cast<size_t>(height) * 3);
    const size_t dstStride = static_cast<size_t>(width) * 3;
    for (int32_t y = 0; y < height; ++y) {
        const uint8_t *lumaRow = lumaData + static_cast<size_t>(y) * static_cast<size_t>(lumaStride);
        const uint8_t *uRow = uData + static_cast<size_t>(y / 2) * static_cast<size_t>(uStride);
        const uint8_t *vRow = vData + static_cast<size_t>(y / 2) * static_cast<size_t>(vStride);
        uint8_t *dst = out.rgb.data() + static_cast<size_t>(y) * dstStride;
        int32_t x = 0;
        for (; x + 1 < width; x += 2) {
            const int u = uRow[x / 2];
            const int v = vRow[x / 2];
            YuvToRgb(lumaRow[x], u, v, dst[0], dst[1], dst[2]);
            YuvToRgb(lumaRow[x + 1], u, v, dst[3], dst[4], dst[5]);
            dst += 6;
        }
        if (x < width) {
            YuvToRgb(lumaRow[x], uRow[x / 2], vRow[x / 2], dst[0], dst[1], dst[2]);
        }
    }
    return true;
}

int32_t PackedBytesPerPixel(ImageFormat format)
{
    switch (format) {
        case ImageFormat::kRgba8888:
        case ImageFormat::kRgbx8888:
        case ImageFormat::kBgra8888:
        case ImageFormat::kBgrx8888:
            return 4;
        case ImageFormat::kRgb8888:
            return 3;
        default:
            return 0;
    }
}

bool DecodePackedRgb(const RawImage &image, ImageFormat format, RgbImage &out, std::string &error)
{
    const int32_t bytesPerPixel = PackedBytesPerPixel(format);
    if (bytesPerPixel == 0) {
        error = "unsupported packed image format";
        return false;
    }
    if (image.planes.empty()) {
        error = "packed image has no plane";
        return false;
    }
    const ImagePlane &plane = image.planes[0];
    const int32_t pixelStride = plane.pixelStride > 1 ? plane.pixelStride : bytesPerPixel;
    if (pixelStride < bytesPerPixel) {
        error = "packed plane pixel stride is smaller than the pixel size";
        return false;
    }
    const int32_t width = image.width;
    const int32_t height = image.height;
    if (plane.width < width || plane.height < height) {
        error = "packed plane is smaller than the image";
        return false;
    }
    const int32_t rowStride = plane.width * pixelStride;
    if (plane.data.size() < static_cast<size_t>(rowStride) * static_cast<size_t>(height)) {
        error = "packed plane data is too small";
        return false;
    }
    const bool bgr = (format == ImageFormat::kBgra8888 || format == ImageFormat::kBgrx8888);
    const int32_t redIndex = bgr ? 2 : 0;
    const int32_t blueIndex = bgr ? 0 : 2;
    const uint8_t *source = plane.data.data();

    out.width = width;
    out.height = height;
    out.rgb.resize(static_cast<size_t>(width) * static_cast<size_t>(height) * 3);
    const size_t dstStride = static_cast<size_t>(width) * 3;
    for (int32_t y = 0; y < height; ++y) {
        const uint8_t *sourceRow = source + static_cast<size_t>(y) * static_cast<size_t>(rowStride);
        uint8_t *dst = out.rgb.data() + static_cast<size_t>(y) * dstStride;
        for (int32_t x = 0; x < width; ++x) {
            const uint8_t *pixel = sourceRow + static_cast<size_t>(x) * static_cast<size_t>(pixelStride);
            dst[0] = pixel[redIndex];
            dst[1] = pixel[1];
            dst[2] = pixel[blueIndex];
            dst += 3;
        }
    }
    return true;
}

// ---------------------------------------------------------------------------
// Quality measurement helper
// ---------------------------------------------------------------------------

struct QualityLumaSource {
    const uint8_t *data = nullptr;
    int32_t rowStride = 0;
    int32_t pixelStride = 1;
    bool yuv = true;
    bool bgr = false;
};

bool ResolveQualityLumaSource(const RawImage &image, QualityLumaSource &source)
{
    if (image.planes.empty() || image.width < 3 || image.height < 3) {
        return false;
    }
    const ImagePlane &plane = image.planes[0];
    switch (image.format) {
        case ImageFormat::kYuv420SemiPlanarNv12:
        case ImageFormat::kYuv420SemiPlanarNv21:
        case ImageFormat::kYuv420Planar:
            if (plane.pixelStride != 1 || plane.width < image.width || plane.height < image.height) {
                return false;
            }
            source.yuv = true;
            source.data = plane.data.data();
            source.rowStride = plane.width;
            source.pixelStride = 1;
            return plane.data.size() >= static_cast<size_t>(source.rowStride) * static_cast<size_t>(image.height);
        case ImageFormat::kRgba8888:
        case ImageFormat::kRgbx8888:
        case ImageFormat::kBgra8888:
        case ImageFormat::kBgrx8888:
        case ImageFormat::kRgb8888: {
            const int32_t bytesPerPixel = PackedBytesPerPixel(image.format);
            if (bytesPerPixel == 0) {
                return false;
            }
            const int32_t pixelStride = plane.pixelStride > 1 ? plane.pixelStride : bytesPerPixel;
            if (pixelStride < bytesPerPixel || plane.width < image.width || plane.height < image.height) {
                return false;
            }
            source.yuv = false;
            source.bgr = (image.format == ImageFormat::kBgra8888 || image.format == ImageFormat::kBgrx8888);
            source.data = plane.data.data();
            source.rowStride = plane.width * pixelStride;
            source.pixelStride = pixelStride;
            return plane.data.size() >= static_cast<size_t>(source.rowStride) * static_cast<size_t>(image.height);
        }
        default:
            return false;
    }
}

} // namespace

// ---------------------------------------------------------------------------
// Raw image copy
// ---------------------------------------------------------------------------

bool CopyARImage(const AREngine_ARSession *session, const AREngine_ARImage *image, RawImage &out,
                 std::string &error)
{
    if (session == nullptr || image == nullptr) {
        error = "camera image is null";
        return false;
    }
    int32_t width = 0;
    int32_t height = 0;
    int32_t planeCount = 0;
    AREngine_ARImageFormat sourceFormat = ARENGINE_IMAGE_UNKNOWN;
    const auto widthStatus = HMS_AREngine_ARImage_GetWidth(session, image, &width);
    const auto heightStatus = HMS_AREngine_ARImage_GetHeight(session, image, &height);
    const auto planeStatus = HMS_AREngine_ARImage_GetPlaneCount(session, image, &planeCount);
    const auto formatStatus = HMS_AREngine_ARImage_GetFormat(session, image, &sourceFormat);
    if (widthStatus != ARENGINE_SUCCESS || heightStatus != ARENGINE_SUCCESS ||
        planeStatus != ARENGINE_SUCCESS || formatStatus != ARENGINE_SUCCESS || width <= 0 ||
        height <= 0 || width > 16384 || height > 16384 || planeCount != 3 ||
        sourceFormat != ARENGINE_IMAGE_YUV_420_888) {
        error = "unsupported CameraImage " + std::to_string(width) + "x" + std::to_string(height) +
                " planes=" + std::to_string(planeCount) + " format=" +
                std::to_string(static_cast<int32_t>(sourceFormat)) + " SDK(w,h,planes,format)=" +
                std::to_string(widthStatus) + "," + std::to_string(heightStatus) + "," +
                std::to_string(planeStatus) + "," + std::to_string(formatStatus);
        return false;
    }

    std::vector<SourcePlane> source;
    if (!ReadSourcePlanes(session, image, planeCount, source, error)) {
        return false;
    }

    RawImage copied;
    copied.width = width;
    copied.height = height;
    copied.source = "arengine_camera_image_capi";
    int64_t timestampNs = 0;
    if (HMS_AREngine_ARImage_GetTimestamp(session, image, &timestampNs) == ARENGINE_SUCCESS) {
        copied.timestampNs = timestampNs;
    }

    if (!CopyYuv420CameraImage(source, width, height, copied, error)) {
        return false;
    }
    out = std::move(copied);
    return true;
}

// ---------------------------------------------------------------------------
// Decode and quality measurement
// ---------------------------------------------------------------------------

bool DecodeRawImage(const RawImage &image, RgbImage &out, std::string &error)
{
    if (image.width <= 0 || image.height <= 0) {
        error = "raw image has invalid dimensions";
        return false;
    }
    RgbImage decoded;
    switch (image.format) {
        case ImageFormat::kYuv420SemiPlanarNv12:
            if (!DecodeYuv420SemiPlanar(image, false, decoded, error)) {
                return false;
            }
            break;
        case ImageFormat::kYuv420SemiPlanarNv21:
            if (!DecodeYuv420SemiPlanar(image, true, decoded, error)) {
                return false;
            }
            break;
        case ImageFormat::kYuv420Planar:
            if (!DecodeYuv420Planar(image, decoded, error)) {
                return false;
            }
            break;
        case ImageFormat::kRgba8888:
        case ImageFormat::kRgbx8888:
        case ImageFormat::kBgra8888:
        case ImageFormat::kBgrx8888:
        case ImageFormat::kRgb8888:
            if (!DecodePackedRgb(image, image.format, decoded, error)) {
                return false;
            }
            break;
        default:
            error = "unsupported raw image format";
            return false;
    }
    out = std::move(decoded);
    return true;
}

bool MeasureImageQuality(const RawImage &image, float roiFraction, FrameQuality &quality)
{
    QualityLumaSource source;
    if (!ResolveQualityLumaSource(image, source)) {
        return false;
    }
    const int32_t width = image.width;
    const int32_t height = image.height;
    const bool yuv = source.yuv;
    const uint8_t *data = source.data;
    const int32_t stride = source.rowStride;
    const int32_t pixelStride = source.pixelStride;
    const int32_t redIndex = source.bgr ? 2 : 0;
    const int32_t blueIndex = source.bgr ? 0 : 2;
    const auto lumaAt = [data, stride, yuv, pixelStride, redIndex, blueIndex](int32_t x, int32_t y) -> int {
        const uint8_t *row = data + static_cast<size_t>(y) * static_cast<size_t>(stride);
        if (yuv) {
            return row[x];
        }
        const uint8_t *pixel = row + static_cast<size_t>(x) * static_cast<size_t>(pixelStride);
        return LumaFromRgb(pixel[redIndex], pixel[1], pixel[blueIndex]);
    };

    float fraction = (roiFraction > 0.0f && roiFraction <= 1.0f) ? roiFraction : 0.5f;
    const int32_t roiWidth = std::min(
        width, std::max(1, static_cast<int32_t>(std::lround(static_cast<double>(width) * fraction))));
    const int32_t roiHeight = std::min(
        height, std::max(1, static_cast<int32_t>(std::lround(static_cast<double>(height) * fraction))));
    const int32_t left = (width - roiWidth) / 2;
    const int32_t top = (height - roiHeight) / 2;
    // The 3x3 Laplacian needs a one-pixel halo, so keep the ROI inside the
    // frame even when roiFraction == 1.
    const int32_t x0 = std::max(1, left);
    const int32_t x1 = std::min(width - 2, left + roiWidth - 1);
    const int32_t y0 = std::max(1, top);
    const int32_t y1 = std::min(height - 2, top + roiHeight - 1);
    if (x1 < x0 || y1 < y0) {
        return false;
    }

    const int32_t columns = x1 - x0 + 1;
    const int32_t rows = y1 - y0 + 1;
    const int32_t maxStep = std::max(columns, rows);
    int32_t step = 1;
    while (step < maxStep) {
        const int64_t sampledColumns = (columns + step - 1) / step;
        const int64_t sampledRows = (rows + step - 1) / step;
        if (sampledColumns * sampledRows <= kMaxQualitySamples) {
            break;
        }
        ++step;
    }

    int64_t count = 0;
    double lumaSum = 0.0;
    double laplacianSum = 0.0;
    double laplacianSumSq = 0.0;
    for (int32_t y = y0; y <= y1; y += step) {
        for (int32_t x = x0; x <= x1; x += step) {
            const int center = lumaAt(x, y);
            const int laplacian =
                4 * center - lumaAt(x, y - 1) - lumaAt(x, y + 1) - lumaAt(x - 1, y) - lumaAt(x + 1, y);
            lumaSum += center;
            laplacianSum += laplacian;
            laplacianSumSq += static_cast<double>(laplacian) * laplacian;
            ++count;
        }
    }
    if (count <= 0) {
        return false;
    }
    const double inverseCount = 1.0 / static_cast<double>(count);
    const double laplacianMean = laplacianSum * inverseCount;
    double variance = laplacianSumSq * inverseCount - laplacianMean * laplacianMean;
    if (variance < 0.0) {
        variance = 0.0;
    }
    quality.sharpness = static_cast<float>(variance);
    quality.meanLuma = static_cast<float>(lumaSum * inverseCount);

    // 4x4 tile grid over the full frame (issue P0-3): the object ROI can be
    // assembled offline from a mask or on-device from the projected anchor
    // without relying on the centre-of-frame statistic alone.
    constexpr int32_t grid = FrameQuality::kTileGrid;
    constexpr int32_t kTileSampleBudget = 12500;
    const int32_t tileW = std::max(1, width / grid);
    const int32_t tileH = std::max(1, height / grid);
    for (int32_t row = 0; row < grid; ++row) {
        for (int32_t col = 0; col < grid; ++col) {
            const int32_t tx0 = col * tileW;
            const int32_t ty0 = row * tileH;
            const int32_t tx1 = (col == grid - 1) ? width : tx0 + tileW;
            const int32_t ty1 = (row == grid - 1) ? height : ty0 + tileH;
            const int32_t cx0 = std::max(1, tx0);
            const int32_t cx1 = std::min(width - 2, tx1 - 1);
            const int32_t cy0 = std::max(1, ty0);
            const int32_t cy1 = std::min(height - 2, ty1 - 1);
            const int32_t index = row * grid + col;
            quality.tileSharpness[index] = 0.0f;
            quality.tileLuma[index] = 0.0f;
            if (cx1 < cx0 || cy1 < cy0) {
                continue;
            }
            const int32_t tileColumns = cx1 - cx0 + 1;
            const int32_t tileRows = cy1 - cy0 + 1;
            int32_t tileStep = 1;
            while (tileStep < std::max(tileColumns, tileRows)) {
                const int64_t sampledColumns = (tileColumns + tileStep - 1) / tileStep;
                const int64_t sampledRows = (tileRows + tileStep - 1) / tileStep;
                if (sampledColumns * sampledRows <= kTileSampleBudget) {
                    break;
                }
                ++tileStep;
            }
            int64_t tileCount = 0;
            double tileLumaSum = 0.0;
            double tileLapSum = 0.0;
            double tileLapSumSq = 0.0;
            for (int32_t y = cy0; y <= cy1; y += tileStep) {
                for (int32_t x = cx0; x <= cx1; x += tileStep) {
                    const int center = lumaAt(x, y);
                    const int laplacian = 4 * center - lumaAt(x, y - 1) - lumaAt(x, y + 1) -
                                          lumaAt(x - 1, y) - lumaAt(x + 1, y);
                    tileLumaSum += center;
                    tileLapSum += laplacian;
                    tileLapSumSq += static_cast<double>(laplacian) * laplacian;
                    ++tileCount;
                }
            }
            if (tileCount > 0) {
                const double tileInv = 1.0 / static_cast<double>(tileCount);
                const double tileMean = tileLapSum * tileInv;
                double tileVariance = tileLapSumSq * tileInv - tileMean * tileMean;
                if (tileVariance < 0.0) {
                    tileVariance = 0.0;
                }
                quality.tileSharpness[index] = static_cast<float>(tileVariance);
                quality.tileLuma[index] = static_cast<float>(tileLumaSum * tileInv);
            }
        }
    }
    return true;
}

// ---------------------------------------------------------------------------
// Depth / confidence (unchanged behaviour from v1.1)
// ---------------------------------------------------------------------------

bool ResolveDepthLayout(int32_t width, int32_t height, int32_t rowStride, int32_t pixelStride,
                        int32_t length, int32_t &rowBytes, bool &padded)
{
    rowBytes = 0;
    padded = false;
    if (width <= 0 || height <= 0 || length <= 0 || rowStride <= 0 || pixelStride <= 0) {
        return false;
    }
    const int64_t rowNeed = static_cast<int64_t>(width) * 2;
    if (pixelStride == 2) {
        // 16-bit samples, row stride in bytes.
        if (rowStride < rowNeed || static_cast<int64_t>(height - 1) * rowStride + rowNeed > length) {
            return false;
        }
        rowBytes = rowStride;
        return true;
    }
    if (pixelStride == 1) {
        // pixelStride reported in samples (1 sample = 16 bits). Row stride may
        // still be bytes (>= 2w) or samples (>= w); accept whichever the buffer
        // length proves. Previously both shapes were rejected, which discarded
        // every acquired depth image with error_code = -2.
        if (rowStride >= rowNeed && static_cast<int64_t>(height - 1) * rowStride + rowNeed <= length) {
            rowBytes = rowStride;
            return true;
        }
        const int64_t sampleRowBytes = static_cast<int64_t>(rowStride) * 2;
        if (rowStride >= width && static_cast<int64_t>(height - 1) * sampleRowBytes + rowNeed <= length) {
            rowBytes = static_cast<int32_t>(sampleRowBytes);
            return true;
        }
        return false;
    }
    // Padded samples: each 16-bit sample starts at x * pixelStride bytes.
    const int64_t lastEnd = static_cast<int64_t>(width - 1) * pixelStride + 2;
    if (rowStride < lastEnd || static_cast<int64_t>(height - 1) * rowStride + lastEnd > length) {
        return false;
    }
    rowBytes = rowStride;
    padded = true;
    return true;
}

bool ReadDepthImage(const AREngine_ARSession *session, const AREngine_ARImage *image,
                    std::vector<uint16_t> &depth, int32_t &width, int32_t &height, int64_t &timestampNs,
                    std::string &error, int32_t *rejectReason)
{
    const auto reject = [rejectReason](DepthReject reason) {
        if (rejectReason != nullptr) {
            *rejectReason = static_cast<int32_t>(reason);
        }
    };
    if (session == nullptr || image == nullptr) {
        error = "depth image is null";
        reject(DepthReject::kMetadata);
        return false;
    }
    int32_t w = 0;
    int32_t h = 0;
    int32_t planeCount = 0;
    if (HMS_AREngine_ARImage_GetWidth(session, image, &w) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetHeight(session, image, &h) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetPlaneCount(session, image, &planeCount) != ARENGINE_SUCCESS || w <= 0 || h <= 0 ||
        planeCount < 1) {
        error = "invalid depth image metadata";
        reject(DepthReject::kMetadata);
        return false;
    }
    const uint8_t *data = nullptr;
    int32_t length = 0;
    if (HMS_AREngine_ARImage_GetPlaneData(session, image, 0, &data, &length) != ARENGINE_SUCCESS || data == nullptr) {
        error = "depth plane data unavailable";
        reject(DepthReject::kPlaneData);
        return false;
    }
    int32_t rowStride = 0;
    int32_t pixelStride = 0;
    if (HMS_AREngine_ARImage_GetPlaneRowStride(session, image, 0, &rowStride) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetPlanePixelStride(session, image, 0, &pixelStride) != ARENGINE_SUCCESS) {
        error = "depth plane stride unavailable";
        reject(DepthReject::kPlaneLayout);
        return false;
    }
    int32_t rowBytes = 0;
    bool padded = false;
    if (!ResolveDepthLayout(w, h, rowStride, pixelStride, length, rowBytes, padded)) {
        error = "depth plane layout unsupported: " + std::to_string(w) + "x" + std::to_string(h) +
                " rowStride=" + std::to_string(rowStride) + " pixelStride=" + std::to_string(pixelStride) +
                " length=" + std::to_string(length);
        reject(DepthReject::kPlaneLayout);
        return false;
    }
    depth.resize(static_cast<size_t>(w) * static_cast<size_t>(h));
    if (!padded) {
        // Tightly packed 16-bit rows: one memcpy per row instead of per pixel.
        for (int32_t y = 0; y < h; ++y) {
            std::memcpy(depth.data() + static_cast<size_t>(y) * static_cast<size_t>(w),
                        data + static_cast<size_t>(y) * static_cast<size_t>(rowBytes),
                        static_cast<size_t>(w) * sizeof(uint16_t));
        }
    } else {
        for (int32_t y = 0; y < h; ++y) {
            const uint8_t *row = data + static_cast<size_t>(y) * static_cast<size_t>(rowBytes);
            for (int32_t x = 0; x < w; ++x) {
                uint16_t value = 0;
                std::memcpy(&value, row + static_cast<size_t>(x) * static_cast<size_t>(pixelStride), sizeof(value));
                depth[static_cast<size_t>(y) * static_cast<size_t>(w) + static_cast<size_t>(x)] = value;
            }
        }
    }
    if (HMS_AREngine_ARImage_GetTimestamp(session, image, &timestampNs) != ARENGINE_SUCCESS) {
        timestampNs = 0;
    }
    width = w;
    height = h;
    reject(DepthReject::kNone);
    return true;
}

bool ReadConfidenceImage(const AREngine_ARSession *session, const AREngine_ARImage *image,
                         std::vector<uint8_t> &confidence, int32_t &width, int32_t &height, std::string &error)
{
    if (session == nullptr || image == nullptr) {
        error = "confidence image is null";
        return false;
    }
    int32_t w = 0;
    int32_t h = 0;
    int32_t planeCount = 0;
    if (HMS_AREngine_ARImage_GetWidth(session, image, &w) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetHeight(session, image, &h) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetPlaneCount(session, image, &planeCount) != ARENGINE_SUCCESS || w <= 0 || h <= 0 ||
        planeCount < 1) {
        error = "invalid confidence image metadata";
        return false;
    }
    const uint8_t *data = nullptr;
    int32_t length = 0;
    if (HMS_AREngine_ARImage_GetPlaneData(session, image, 0, &data, &length) != ARENGINE_SUCCESS || data == nullptr) {
        error = "confidence plane data unavailable";
        return false;
    }
    int32_t rowStride = 0;
    int32_t pixelStride = 0;
    if (HMS_AREngine_ARImage_GetPlaneRowStride(session, image, 0, &rowStride) != ARENGINE_SUCCESS ||
        HMS_AREngine_ARImage_GetPlanePixelStride(session, image, 0, &pixelStride) != ARENGINE_SUCCESS ||
        !PlaneFits(w, h, rowStride, pixelStride, 1, length)) {
        error = "confidence plane length is too small";
        return false;
    }
    confidence.resize(static_cast<size_t>(w) * static_cast<size_t>(h));
    for (int32_t y = 0; y < h; ++y) {
        const uint8_t *row = data + static_cast<size_t>(y) * static_cast<size_t>(rowStride);
        for (int32_t x = 0; x < w; ++x) {
            const uint8_t raw = row[static_cast<size_t>(x) * static_cast<size_t>(pixelStride)];
            // AR Engine returns 0 (low), 1 (medium), 2 (high). Normalize to 0/128/255.
            confidence[static_cast<size_t>(y) * static_cast<size_t>(w) + static_cast<size_t>(x)] =
                (raw == 2) ? 255 : (raw == 1) ? 128 : 0;
        }
    }
    width = w;
    height = h;
    return true;
}

} // namespace ARCapture
