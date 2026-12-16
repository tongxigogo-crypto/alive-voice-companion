#pragma once

#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#include <lvgl.h>

#include <cstddef>
#include <cstdint>
#include <string>

#include "ame_assets_generated.h"
#include "display.h"

// Layered renderer for the Ame (小逼嘎 / 阿美) 12 core expressions.
//
// All sprites (L1 base + L2 eyes + L3 shades + L4 mouth/symbol + baked
// background/status bar/labels) are packed into ame_assets.bin and embedded in
// the application image, so no PNG decoder, extra font, or assets partition
// modification is needed at runtime.
class AmeDisplay : public Display {
public:
    AmeDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel, int width,
               int height);
    ~AmeDisplay() override;

    void SetEmotion(const char* emotion) override;
    void SetStatus(const char* status) override;
    void SetInteractionMode(bool automatic) override;
    void SetChatMessage(const char* role, const char* content) override;
    void ClearChatMessages() override;
    void SetTheme(Theme* theme) override;
    void ShowNotification(const char* notification, int duration_ms = 3000) override;
    void UpdateStatusBar(bool update_all = false) override;
    void SetPowerSaveMode(bool on) override;
    void SetHideSubtitle(bool hide) override;
    void SetupUI() override;

    bool MountAssets(const char* partition_label) override;
    void UnmountAssets() override;
    bool GetAssetData(const std::string& name, const uint8_t*& data, size_t& size) override;
    void LoadAssets() override;

protected:
    bool Lock(int timeout_ms = 0) override;
    void Unlock() override;

private:
    static void TimerCb(lv_timer_t* timer);

    bool BuildDescriptorsLocked();
    void BuildUiLocked();
    void ApplySpriteLocked(lv_obj_t* img, int sprite_id);
    void ApplyEmotionLocked(int idx);
    void UpdateStateLabelLocked(int state);
    void TickLipSyncLocked(int64_t now_ms, bool force);
    int ResolveEmotion(const char* emotion) const;
    int MapStatus(const char* status) const;

    esp_lcd_panel_io_handle_t panel_io_ = nullptr;
    esp_lcd_panel_handle_t panel_ = nullptr;
    lv_display_t* lv_display_ = nullptr;
    lv_timer_t* lip_timer_ = nullptr;

    lv_obj_t* bg_img_ = nullptr;
    lv_obj_t* base_img_ = nullptr;
    lv_obj_t* eyes_img_ = nullptr;
    lv_obj_t* shades_img_ = nullptr;
    lv_obj_t* mouth_img_ = nullptr;
    lv_obj_t* symbol_img_ = nullptr;
    lv_obj_t* expr_label_img_ = nullptr;
    lv_obj_t* state_label_img_ = nullptr;

    lv_image_dsc_t descriptors_[kAmeSpriteCount] = {};
    const uint8_t* pack_ = nullptr;
    size_t pack_size_ = 0;

    int emotion_idx_ = 0;
    int state_id_ = 0;
    int cur_mouth_ = -1;
    bool speaking_ = false;
    bool automatic_mode_ = true;
    bool power_save_ = false;
    bool initialised_ = false;
};