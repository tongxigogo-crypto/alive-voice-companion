#pragma once

#include <atomic>
#include <cmath>
#include <cstddef>
#include <cstdint>

#include <esp_timer.h>

// Tiny lock-free hand-off from the audio output task to AmeDisplay's LVGL timer.
// The audio task publishes the normalized RMS of each TTS PCM chunk; the display
// only reads the latest value and falls back to the current expression's mouth
// when no fresh audio has arrived for a while.
namespace ame_lip_sync {

struct State {
    std::atomic<float> rms{0.0f};
    std::atomic<int64_t> updated_ms{0};
    std::atomic<uint32_t> seq{0};
};

inline State& GetState() {
    static State state;
    return state;
}

inline int64_t NowMs() { return esp_timer_get_time() / 1000; }

inline void PublishPcm(const int16_t* pcm, size_t count) {
    if (pcm == nullptr || count == 0) {
        return;
    }
    double sum = 0.0;
    for (size_t i = 0; i < count; ++i) {
        const double v = static_cast<double>(pcm[i]) / 32768.0;
        sum += v * v;
    }
    const float rms = static_cast<float>(std::sqrt(sum / static_cast<double>(count)));
    auto& state = GetState();
    state.rms.store(rms, std::memory_order_relaxed);
    state.updated_ms.store(NowMs(), std::memory_order_relaxed);
    state.seq.fetch_add(1, std::memory_order_release);
}

}  // namespace ame_lip_sync