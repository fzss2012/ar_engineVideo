/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "png_writer.h"

#include <zlib.h>

#include <cstring>
#include <fstream>
#include <limits>
#include <vector>

namespace ARCapture {
namespace {

void WriteU32(std::ofstream &out, uint32_t value)
{
    const uint8_t bytes[4] = {
        static_cast<uint8_t>((value >> 24) & 0xFF),
        static_cast<uint8_t>((value >> 16) & 0xFF),
        static_cast<uint8_t>((value >> 8) & 0xFF),
        static_cast<uint8_t>(value & 0xFF),
    };
    out.write(reinterpret_cast<const char *>(bytes), 4);
}

void WriteChunk(std::ofstream &out, const char type[4], const std::vector<uint8_t> &data)
{
    WriteU32(out, static_cast<uint32_t>(data.size()));
    out.write(type, 4);
    if (!data.empty()) {
        out.write(reinterpret_cast<const char *>(data.data()), static_cast<std::streamsize>(data.size()));
    }
    uLong crc = crc32(0L, Z_NULL, 0);
    crc = crc32(crc, reinterpret_cast<const Bytef *>(type), 4);
    if (!data.empty()) {
        crc = crc32(crc, reinterpret_cast<const Bytef *>(data.data()), static_cast<uInt>(data.size()));
    }
    WriteU32(out, static_cast<uint32_t>(crc));
}

std::vector<uint8_t> Compress(const std::vector<uint8_t> &raw)
{
    uLongf bound = compressBound(static_cast<uLong>(raw.size()));
    std::vector<uint8_t> compressed(bound);
    uLongf compressedSize = bound;
    int ret = compress2(compressed.data(), &compressedSize, raw.data(), static_cast<uLong>(raw.size()),
                        Z_DEFAULT_COMPRESSION);
    if (ret != Z_OK) {
        return {};
    }
    compressed.resize(compressedSize);
    return compressed;
}

bool WritePng(const std::string &path, const std::vector<uint8_t> &raw, int32_t width, int32_t height,
              uint8_t bitDepth)
{
    if (width <= 0 || height <= 0 || raw.empty()) {
        return false;
    }
    std::vector<uint8_t> compressed = Compress(raw);
    if (compressed.empty()) {
        return false;
    }

    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) {
        return false;
    }
    const uint8_t signature[8] = {0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'};
    out.write(reinterpret_cast<const char *>(signature), 8);

    std::vector<uint8_t> ihdr(13);
    ihdr[0] = static_cast<uint8_t>((width >> 24) & 0xFF);
    ihdr[1] = static_cast<uint8_t>((width >> 16) & 0xFF);
    ihdr[2] = static_cast<uint8_t>((width >> 8) & 0xFF);
    ihdr[3] = static_cast<uint8_t>(width & 0xFF);
    ihdr[4] = static_cast<uint8_t>((height >> 24) & 0xFF);
    ihdr[5] = static_cast<uint8_t>((height >> 16) & 0xFF);
    ihdr[6] = static_cast<uint8_t>((height >> 8) & 0xFF);
    ihdr[7] = static_cast<uint8_t>(height & 0xFF);
    ihdr[8] = bitDepth; // bit depth
    ihdr[9] = 0;        // color type: grayscale
    ihdr[10] = 0;       // compression
    ihdr[11] = 0;       // filter
    ihdr[12] = 0;       // interlace
    WriteChunk(out, "IHDR", ihdr);
    WriteChunk(out, "IDAT", compressed);
    WriteChunk(out, "IEND", {});
    out.flush();
    out.close();
    return static_cast<bool>(out);
}

} // namespace

bool WritePngGray8(const std::string &path, const uint8_t *data, int32_t width, int32_t height,
                   int32_t rowStrideBytes)
{
    if (data == nullptr || width <= 0 || height <= 0 || rowStrideBytes < width) {
        return false;
    }
    const size_t rowBytes = static_cast<size_t>(width) + 1;
    std::vector<uint8_t> raw(rowBytes * static_cast<size_t>(height));
    for (int32_t y = 0; y < height; ++y) {
        uint8_t *dst = raw.data() + static_cast<size_t>(y) * rowBytes;
        dst[0] = 0; // filter type: none
        std::memcpy(dst + 1, data + static_cast<size_t>(y) * static_cast<size_t>(rowStrideBytes),
                    static_cast<size_t>(width));
    }
    return WritePng(path, raw, width, height, 8);
}

bool WritePngGray16(const std::string &path, const uint16_t *data, int32_t width, int32_t height,
                    int32_t rowStrideBytes)
{
    if (data == nullptr || width <= 0 || height <= 0 || width > std::numeric_limits<int32_t>::max() / 2 ||
        rowStrideBytes < width * 2) {
        return false;
    }
    const size_t rowBytes = static_cast<size_t>(width) * 2 + 1;
    std::vector<uint8_t> raw(rowBytes * static_cast<size_t>(height));
    for (int32_t y = 0; y < height; ++y) {
        uint8_t *dst = raw.data() + static_cast<size_t>(y) * rowBytes;
        dst[0] = 0; // filter type: none
        const uint8_t *src = reinterpret_cast<const uint8_t *>(data) +
                             static_cast<size_t>(y) * static_cast<size_t>(rowStrideBytes);
        for (int32_t x = 0; x < width; ++x) {
            uint16_t value;
            std::memcpy(&value, src + x * sizeof(value), sizeof(value));
            dst[1 + x * 2] = static_cast<uint8_t>((value >> 8) & 0xFF);
            dst[2 + x * 2] = static_cast<uint8_t>(value & 0xFF);
        }
    }
    return WritePng(path, raw, width, height, 16);
}

} // namespace ARCapture
