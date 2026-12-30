#include <stdbool.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <stdatomic.h>

#include "driver/uart.h"
#include "esp_bt.h"
#include "esp_bt_main.h"
#include "esp_gap_bt_api.h"
#include "esp_hf_client_api.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "freertos/stream_buffer.h"
#include "nvs.h"
#include "nvs_flash.h"

enum {
    SERIAL_BAUD = 460800,
    MAX_PAYLOAD = 640,
    ARM_TIMEOUT_MS = 1500,
    BOARD_TEST_TIMEOUT_MS = 90000,
    HFP_RETRY_MS = 8000,
    ANSWER_DELAY_MS = 1200,
    ANSWER_TIMEOUT_MS = 5000,
    OUTBOUND_TIMEOUT_MS = 20000,
    LOG_BUFFER_SIZE = 8192,
    LOG_LINE_MAX = 192,
};

enum frame_type {
    ARM = 1,
    PLAY = 2,
    DIAL = 3,
    HANGUP = 4,
    LIST_BONDS = 5,
    CLEAR_BONDS = 6,
    DUMP_LOG = 7,
    FLUSH = 8,
    STATUS = 16,
    RING = 17,
    START = 18,
    STOP = 19,
    CAPTURE = 20,
    BOARD_AUDIO = 21,
    NOTICE = 22,
    BONDS = 23,
    LOG = 24,
    LOG_END = 25,
};

#define MAX_BONDS 16

enum arm_mode { DISABLED, HOST_AUDIO, BOARD_ECHO, BOARD_LISTEN };

static const uint8_t magic[] = { 'P', 'H', 0xa5, 0x5a };
#define HEADER_SIZE (sizeof(magic) + 3)

typedef struct {
    esp_hf_client_cb_event_t type;
    int value;
    esp_bd_addr_t peer;
} hfp_event_t;

typedef struct {
    bool connected;
    bool profile_ready;
    bool armed;
    bool ringing;
    bool call_active;
    bool managed_call;
    bool audio_requested;
    bool audio_released;
    bool test_used;
    bool audio_reported;
    bool dial_pending;
    bool outbound;
    enum arm_mode mode;
    int audio_rate;
    int64_t arm_until_ms;
    int64_t ring_at_ms;
    int64_t call_requested_ms;
    int64_t dial_at_ms;
    int64_t next_connect_ms;
    esp_bd_addr_t peer;
} phone_t;

static QueueHandle_t events;
static StreamBufferHandle_t captured_pcm;
static StreamBufferHandle_t playback_pcm;
static atomic_bool streaming;
static atomic_int stream_mode;
static atomic_bool board_audio_received;
static atomic_uint tx_underruns;
static atomic_uint tx_underrun_bytes;
static atomic_uint play_drops;
static atomic_uint capture_drops;
static atomic_uint serial_resyncs;
static atomic_int last_play_ms;
static int bond_cursor;

static char log_ring[LOG_BUFFER_SIZE];
static size_t log_read_pos;
static size_t log_write_pos;
static size_t log_used;
static uint32_t log_overwritten;
static SemaphoreHandle_t log_mutex;

static void send_frame(enum frame_type type, const void *payload, size_t size);

static void board_log(const char *fmt, ...)
{
    if (!log_mutex) {
        return;
    }
    char line[LOG_LINE_MAX];
    int prefix = snprintf(line, sizeof(line), "[%lld] ",
                          (long long)(esp_timer_get_time() / 1000));
    if (prefix < 0 || prefix >= (int)sizeof(line) - 1) {
        return;
    }
    va_list args;
    va_start(args, fmt);
    int written = vsnprintf(line + prefix, sizeof(line) - (size_t)prefix - 1, fmt, args);
    va_end(args);
    if (written < 0) {
        return;
    }
    size_t length = (size_t)prefix + (size_t)written;
    if (length > sizeof(line) - 2) {
        length = sizeof(line) - 2;
    }
    line[length++] = '\n';

    if (xSemaphoreTake(log_mutex, 0) != pdTRUE) {
        return;
    }
    while (log_used + length > LOG_BUFFER_SIZE && log_used > 0) {
        char dropped;
        do {
            dropped = log_ring[log_read_pos];
            log_read_pos = (log_read_pos + 1) % LOG_BUFFER_SIZE;
            --log_used;
            ++log_overwritten;
        } while (log_used > 0 && dropped != '\n');
    }
    for (size_t index = 0; index < length; ++index) {
        log_ring[log_write_pos] = line[index];
        log_write_pos = (log_write_pos + 1) % LOG_BUFFER_SIZE;
    }
    log_used += length;
    xSemaphoreGive(log_mutex);
}

static void dump_log_ring(void)
{
    static char snapshot[LOG_BUFFER_SIZE];
    size_t length = 0;
    uint32_t overwritten = 0;
    if (xSemaphoreTake(log_mutex, pdMS_TO_TICKS(100)) == pdTRUE) {
        length = log_used;
        overwritten = log_overwritten;
        for (size_t index = 0; index < length; ++index) {
            snapshot[index] = log_ring[(log_read_pos + index) % LOG_BUFFER_SIZE];
        }
        xSemaphoreGive(log_mutex);
    }
    for (size_t offset = 0; offset < length;) {
        size_t chunk = length - offset;
        if (chunk > MAX_PAYLOAD) {
            chunk = MAX_PAYLOAD;
        }
        send_frame(LOG, snapshot + offset, chunk);
        offset += chunk;
    }
    uint8_t end[4] = {
        (uint8_t)(overwritten & 0xff),
        (uint8_t)((overwritten >> 8) & 0xff),
        (uint8_t)((overwritten >> 16) & 0xff),
        (uint8_t)((overwritten >> 24) & 0xff),
    };
    send_frame(LOG_END, end, sizeof(end));
}

static void format_addr(const uint8_t *addr, char *text, size_t size)
{
    snprintf(text, size, "%02X:%02X:%02X:%02X:%02X:%02X",
             addr[0], addr[1], addr[2], addr[3], addr[4], addr[5]);
}

static bool is_board_test(enum arm_mode mode)
{
    return mode == BOARD_ECHO || mode == BOARD_LISTEN;
}

static void send_frame(enum frame_type type, const void *payload, size_t size)
{
    uint8_t frame[HEADER_SIZE + MAX_PAYLOAD];
    memcpy(frame, magic, sizeof(magic));
    frame[sizeof(magic)] = type;
    frame[sizeof(magic) + 1] = size & 0xff;
    frame[sizeof(magic) + 2] = size >> 8;
    if (size) {
        memcpy(frame + HEADER_SIZE, payload, size);
    }
    uart_write_bytes(UART_NUM_0, frame, HEADER_SIZE + size);
}

static void notice(const char *text)
{
    board_log("%s", text);
    send_frame(NOTICE, text, strlen(text));
}

static void send_bond_list(void)
{
    esp_bd_addr_t peers[MAX_BONDS];
    int count = esp_bt_gap_get_bond_device_num();
    if (count < 0) {
        count = 0;
    }
    if (count > MAX_BONDS) {
        count = MAX_BONDS;
    }
    if (count > 0 && esp_bt_gap_get_bond_device_list(&count, peers) != ESP_OK) {
        count = 0;
    }
    uint8_t payload[1 + MAX_BONDS * sizeof(esp_bd_addr_t)];
    payload[0] = (uint8_t)count;
    if (count > 0) {
        memcpy(payload + 1, peers, (size_t)count * sizeof(esp_bd_addr_t));
    }
    send_frame(BONDS, payload, 1 + (size_t)count * sizeof(esp_bd_addr_t));
}

static void remember_peer_index(esp_bd_addr_t peer)
{
    esp_bd_addr_t peers[MAX_BONDS];
    int count = MAX_BONDS;
    if (esp_bt_gap_get_bond_device_list(&count, peers) != ESP_OK) {
        return;
    }
    for (int i = 0; i < count; ++i) {
        if (memcmp(peers[i], peer, sizeof(esp_bd_addr_t)) == 0) {
            bond_cursor = i;
            break;
        }
    }
    nvs_handle_t handle;
    if (nvs_open("phone", NVS_READWRITE, &handle) == ESP_OK) {
        nvs_set_blob(handle, "peer", peer, sizeof(esp_bd_addr_t));
        nvs_commit(handle);
        nvs_close(handle);
    }
}

static void load_last_peer_index(void)
{
    nvs_handle_t handle;
    esp_bd_addr_t peer;
    size_t length = sizeof(peer);
    if (nvs_open("phone", NVS_READONLY, &handle) != ESP_OK) {
        return;
    }
    if (nvs_get_blob(handle, "peer", peer, &length) == ESP_OK && length == sizeof(peer)) {
        esp_bd_addr_t peers[MAX_BONDS];
        int count = MAX_BONDS;
        if (esp_bt_gap_get_bond_device_list(&count, peers) == ESP_OK) {
            for (int i = 0; i < count; ++i) {
                if (memcmp(peers[i], peer, sizeof(esp_bd_addr_t)) == 0) {
                    bond_cursor = i;
                    break;
                }
            }
        }
    }
    nvs_close(handle);
}

static void connect_next_bonded_peer(void)
{
    esp_bd_addr_t peers[MAX_BONDS];
    int count = esp_bt_gap_get_bond_device_num();
    if (count <= 0) {
        return;
    }
    if (count > MAX_BONDS) {
        count = MAX_BONDS;
    }
    if (esp_bt_gap_get_bond_device_list(&count, peers) != ESP_OK || count <= 0) {
        return;
    }
    if (bond_cursor >= count) {
        bond_cursor = 0;
    }
    for (int attempt = 0; attempt < count; ++attempt) {
        int index = (bond_cursor + attempt) % count;
        if (esp_hf_client_connect(peers[index]) == ESP_OK) {
            char addr[18];
            format_addr(peers[index], addr, sizeof(addr));
            board_log("connect peer %s (index %d/%d)", addr, index, count);
            bond_cursor = (index + 1) % count;
            return;
        }
    }
    board_log("connect peer failed for %d bonded device(s)", count);
}

static void reset_stats(void)
{
    atomic_store(&tx_underruns, 0);
    atomic_store(&tx_underrun_bytes, 0);
    atomic_store(&play_drops, 0);
    atomic_store(&capture_drops, 0);
    atomic_store(&serial_resyncs, 0);
    atomic_store(&last_play_ms, (int)(esp_timer_get_time() / 1000) - 1000);
}

static void report_stats(void)
{
    char text[128];
    snprintf(text, sizeof(text), "STAT underrun=%u/%u playdrop=%u rxdrop=%u resync=%u",
             atomic_load(&tx_underruns), atomic_load(&tx_underrun_bytes),
             atomic_load(&play_drops), atomic_load(&capture_drops),
             atomic_load(&serial_resyncs));
    notice(text);
}

static void stop_stream(void)
{
    if (atomic_exchange(&streaming, false)) {
        xStreamBufferReset(captured_pcm);
        xStreamBufferReset(playback_pcm);
        report_stats();
        send_frame(STOP, NULL, 0);
    }
}

static void finish_call(phone_t *phone)
{
    if (phone->managed_call || phone->dial_pending || phone->outbound ||
        phone->call_active || atomic_load(&streaming)) {
        board_log("finish_call mode=%d managed=%d call_active=%d audio_rate=%d",
                  phone->mode, phone->managed_call, phone->call_active, phone->audio_rate);
    }
    if (is_board_test(phone->mode) && phone->managed_call) {
        phone->armed = false;
        phone->test_used = true;
    }
    phone->managed_call = false;
    phone->dial_pending = false;
    phone->outbound = false;
    stop_stream();
}

static void disarm(phone_t *phone)
{
    if (phone->armed || phone->managed_call || phone->dial_pending || phone->outbound ||
        atomic_load(&streaming)) {
        board_log("disarm mode=%d armed=%d managed=%d", phone->mode, phone->armed,
                  phone->managed_call);
    }
    phone->armed = false;
    if (phone->managed_call && phone->audio_rate) {
        phone->audio_released = esp_hf_client_disconnect_audio(phone->peer) == ESP_OK;
    }
    finish_call(phone);
}

static void receive_pcm(const uint8_t *pcm, uint32_t length)
{
    if (atomic_load(&streaming)) {
        enum arm_mode mode = atomic_load(&stream_mode);
        if (mode == BOARD_LISTEN) {
            if (!atomic_load(&board_audio_received)) {
                for (uint32_t i = 0; i + 1 < length; i += 2) {
                    int16_t sample = (int16_t)(pcm[i] | ((uint16_t)pcm[i + 1] << 8));
                    if (sample > 64 || sample < -64) {
                        atomic_store(&board_audio_received, true);
                        break;
                    }
                }
            }
        } else {
            StreamBufferHandle_t destination = mode == BOARD_ECHO ? playback_pcm : captured_pcm;
            if (length <= xStreamBufferSpacesAvailable(destination)) {
                xStreamBufferSend(destination, pcm, length, 0);
                if (mode == BOARD_ECHO) {
                    atomic_store(&board_audio_received, true);
                }
            } else {
                atomic_fetch_add(&capture_drops, 1);
            }
        }
    }
    esp_hf_client_outgoing_data_ready();
}

static uint32_t transmit_pcm(uint8_t *pcm, uint32_t length)
{
    size_t count = 0;
    if (atomic_load(&streaming)) {
        count = xStreamBufferReceive(playback_pcm, pcm, length, 0);
        if (count < length) {
            int now = (int)(esp_timer_get_time() / 1000);
            if ((int)(now - atomic_load(&last_play_ms)) < 100) {
                atomic_fetch_add(&tx_underruns, 1);
                atomic_fetch_add(&tx_underrun_bytes, (unsigned)(length - count));
            }
        }
    }
    memset(pcm + count, 0, length - count);
    return length;
}

static void on_hfp_event(esp_hf_client_cb_event_t type, esp_hf_client_cb_param_t *params)
{
    hfp_event_t event = { .type = type };
    switch (type) {
    case ESP_HF_CLIENT_PROF_STATE_EVT:
        event.value = params->prof_stat.state;
        break;
    case ESP_HF_CLIENT_CONNECTION_STATE_EVT:
        event.value = params->conn_stat.state;
        memcpy(event.peer, params->conn_stat.remote_bda, sizeof(event.peer));
        break;
    case ESP_HF_CLIENT_AUDIO_STATE_EVT:
        event.value = params->audio_stat.state;
        if (event.value == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED ||
            event.value == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED_MSBC) {
            esp_hf_client_register_data_callback(receive_pcm, transmit_pcm);
        }
        {
            char text[24];
            snprintf(text, sizeof(text), "AUDIO %d", event.value);
            notice(text);
        }
        break;
    case ESP_HF_CLIENT_CIND_CALL_EVT:
        event.value = params->call.status;
        {
            char text[24];
            snprintf(text, sizeof(text), "CALL %d", event.value);
            notice(text);
        }
        break;
    case ESP_HF_CLIENT_CIND_CALL_SETUP_EVT:
        event.value = params->call_setup.status;
        {
            char text[24];
            snprintf(text, sizeof(text), "SETUP %d", event.value);
            notice(text);
        }
        break;
    default:
        return;
    }
    xQueueSend(events, &event, 0);
}

static void update_call(phone_t *phone, const hfp_event_t *event, int64_t now)
{
    switch (event->type) {
    case ESP_HF_CLIENT_PROF_STATE_EVT:
        phone->profile_ready = event->value == ESP_HF_INIT_SUCCESS;
        board_log("profile state %d ready=%d", event->value, phone->profile_ready);
        break;
    case ESP_HF_CLIENT_CONNECTION_STATE_EVT: {
        phone->next_connect_ms = now + HFP_RETRY_MS;
        char addr[18];
        format_addr(event->peer, addr, sizeof(addr));
        board_log("connection state %d peer %s", event->value, addr);
        if (event->value == ESP_HF_CLIENT_CONNECTION_STATE_SLC_CONNECTED) {
            phone->connected = true;
            memcpy(phone->peer, event->peer, sizeof(phone->peer));
            remember_peer_index(phone->peer);
        } else if (event->value == ESP_HF_CLIENT_CONNECTION_STATE_DISCONNECTED) {
            phone->connected = false;
            phone->ringing = false;
            phone->call_active = false;
            phone->audio_rate = 0;
            finish_call(phone);
        }
        break;
    }
    case ESP_HF_CLIENT_AUDIO_STATE_EVT:
        phone->audio_released = false;
        if (event->value == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED_MSBC) {
            phone->audio_rate = 16000;
        } else if (event->value == ESP_HF_CLIENT_AUDIO_STATE_CONNECTED) {
            phone->audio_rate = 8000;
        } else if (event->value == ESP_HF_CLIENT_AUDIO_STATE_DISCONNECTED) {
            phone->audio_rate = 0;
            if (atomic_load(&streaming)) {
                finish_call(phone);
            }
        }
        board_log("audio state %d rate=%d", event->value, phone->audio_rate);
        break;
    case ESP_HF_CLIENT_CIND_CALL_EVT:
        if (event->value == ESP_HF_CALL_STATUS_NO_CALLS && phone->call_active) {
            finish_call(phone);
        }
        phone->call_active = event->value == ESP_HF_CALL_STATUS_CALL_IN_PROGRESS;
        board_log("call status %d active=%d", event->value, phone->call_active);
        break;
    case ESP_HF_CLIENT_CIND_CALL_SETUP_EVT:
        board_log("call setup %d", event->value);
        if (event->value == ESP_HF_CALL_SETUP_STATUS_INCOMING) {
            if (!phone->ringing && !phone->call_active) {
                phone->ringing = true;
                phone->ring_at_ms = now;
                phone->audio_requested = false;
                board_log("incoming call ringing");
                send_frame(RING, NULL, 0);
            }
        } else if (event->value == ESP_HF_CALL_SETUP_STATUS_OUTGOING_DIALING ||
                   event->value == ESP_HF_CALL_SETUP_STATUS_OUTGOING_ALERTING) {
            phone->ringing = false;
            bool managed_outbound = (phone->mode == BOARD_LISTEN && phone->armed) ||
                                    (phone->mode == HOST_AUDIO && phone->outbound);
            if (managed_outbound && !phone->managed_call) {
                phone->managed_call = true;
                phone->audio_requested = false;
                phone->call_requested_ms = now;
                phone->dial_pending = false;
                board_log("managed outbound detected mode=%d", phone->mode);
            } else if (!managed_outbound && phone->mode != BOARD_LISTEN && !phone->call_active) {
                phone->managed_call = false;
            }
        } else {
            phone->ringing = false;
        }
        break;
    default:
        break;
    }
}

static void service_call(phone_t *phone, int64_t now)
{
    if (phone->armed && now >= phone->arm_until_ms) {
        board_log("arm timeout, test_used=%d", phone->test_used);
        if (is_board_test(phone->mode)) {
            phone->test_used = true;
        }
        disarm(phone);
    }
    if (phone->connected && phone->call_active && !phone->managed_call &&
        phone->audio_rate && !phone->audio_released) {
        bool released = esp_hf_client_disconnect_audio(phone->peer) == ESP_OK;
        phone->audio_released = released;
        if (released) {
            board_log("unmanaged call, disconnect audio");
        }
    }
    if (phone->armed && phone->profile_ready && !phone->connected && now >= phone->next_connect_ms) {
        phone->next_connect_ms = now + HFP_RETRY_MS;
        connect_next_bonded_peer();
    }
    if (phone->dial_pending && now - phone->dial_at_ms >= ANSWER_TIMEOUT_MS) {
        board_log("dial pending timeout");
        phone->dial_pending = false;
        phone->outbound = false;
    }
    if (!phone->armed || !phone->connected) {
        return;
    }
    int connect_timeout = (phone->mode == BOARD_LISTEN || phone->outbound)
                              ? OUTBOUND_TIMEOUT_MS
                              : ANSWER_TIMEOUT_MS;
    if (phone->managed_call && !phone->call_active && now - phone->call_requested_ms >= connect_timeout) {
        board_log("managed call timeout mode=%d outbound=%d", phone->mode, phone->outbound);
        finish_call(phone);
    }
    if (phone->mode != BOARD_LISTEN && phone->ringing && !phone->managed_call && !phone->call_active &&
        now - phone->ring_at_ms >= ANSWER_DELAY_MS) {
        phone->ringing = false;
        phone->managed_call = esp_hf_client_answer_call() == ESP_OK;
        phone->call_requested_ms = now;
        board_log("auto answer result=%d", phone->managed_call);
    }
    if (!phone->managed_call || !phone->call_active || atomic_load(&streaming)) {
        return;
    }
    if (phone->audio_rate) {
        xStreamBufferReset(captured_pcm);
        xStreamBufferReset(playback_pcm);
        phone->audio_reported = false;
        atomic_store(&board_audio_received, false);
        atomic_store(&stream_mode, phone->mode);
        reset_stats();
        uint8_t rate[2] = { phone->audio_rate & 0xff, phone->audio_rate >> 8 };
        send_frame(START, rate, sizeof(rate));
        atomic_store(&streaming, true);
        board_log("stream start mode=%d rate=%d", phone->mode, phone->audio_rate);
    } else if (!phone->audio_requested && now - phone->call_requested_ms >= 700) {
        phone->audio_requested = esp_hf_client_connect_audio(phone->peer) == ESP_OK;
        board_log("request audio result=%d", phone->audio_requested);
    }
}

static void handle_serial(phone_t *phone, uint8_t type, const uint8_t *data, size_t size)
{
    if (type == ARM && size == 1) {
        int64_t now = esp_timer_get_time() / 1000;
        enum arm_mode old_mode = phone->mode;
        bool old_armed = phone->armed;
        if (data[0] == DISABLED) {
            disarm(phone);
            phone->mode = DISABLED;
            phone->test_used = false;
        } else if (data[0] == HOST_AUDIO && (!is_board_test(phone->mode) || !phone->armed)) {
            phone->mode = HOST_AUDIO;
            phone->arm_until_ms = now + ARM_TIMEOUT_MS;
            phone->armed = true;
        } else if (is_board_test(data[0]) && !phone->test_used && !phone->managed_call &&
                   (phone->mode != data[0] || !phone->armed)) {
            phone->mode = data[0];
            phone->arm_until_ms = now + BOARD_TEST_TIMEOUT_MS;
            phone->armed = true;
        }
        if (phone->mode != old_mode || phone->armed != old_armed) {
            board_log("arm command=%d mode=%d armed=%d", data[0], phone->mode, phone->armed);
        }
        uint8_t status = (phone->connected ? 1 : 0) | (phone->armed ? 2 : 0) |
                         (is_board_test(phone->mode) ? 4 : 0) | (phone->mode == BOARD_LISTEN ? 8 : 0);
        send_frame(STATUS, &status, sizeof(status));
    } else if (type == PLAY) {
        if (size && size % 2 == 0 && atomic_load(&streaming) &&
            atomic_load(&stream_mode) == HOST_AUDIO) {
            if (size <= xStreamBufferSpacesAvailable(playback_pcm)) {
                xStreamBufferSend(playback_pcm, data, size, 0);
                atomic_store(&last_play_ms, (int)(esp_timer_get_time() / 1000));
            } else {
                atomic_fetch_add(&play_drops, 1);
            }
        }
    } else if (type == DIAL) {
        if (size == 0 || size >= 32) {
            notice("DIAL_BAD_SIZE");
        } else if (!phone->connected) {
            notice("DIAL_NOT_CONNECTED");
        } else if (!phone->armed) {
            notice("DIAL_DISARMED");
        } else if (phone->mode != HOST_AUDIO) {
            notice("DIAL_WRONG_MODE");
        } else if (phone->managed_call || phone->call_active) {
            notice("DIAL_BUSY");
        } else if (phone->outbound) {
            notice("DIAL_PENDING");
        } else {
            bool valid = true;
            for (size_t i = 0; i < size; ++i) {
                char c = (char)data[i];
                if (!((c >= '0' && c <= '9') || c == '+' || c == '*' || c == '#')) {
                    valid = false;
                    break;
                }
            }
            if (!valid) {
                notice("DIAL_BAD_NUMBER");
            } else {
                char number[32];
                memcpy(number, data, size);
                number[size] = 0;
                if (esp_hf_client_dial(number) == ESP_OK) {
                    phone->dial_pending = true;
                    phone->outbound = true;
                    phone->dial_at_ms = esp_timer_get_time() / 1000;
                    notice("DIAL_OK");
                } else {
                    notice("DIAL_ERR");
                }
            }
        }
    } else if (type == HANGUP && size == 0) {
        if (!phone->connected) {
            notice("HANGUP_NOT_CONNECTED");
        } else if (!phone->managed_call && !phone->call_active && !phone->ringing) {
            notice("HANGUP_NO_CALL");
        } else if (esp_hf_client_reject_call() == ESP_OK) {
            notice("HANGUP_OK");
        } else {
            notice("HANGUP_ERR");
        }
    } else if (type == FLUSH && size == 0) {
        if (atomic_load(&streaming) && atomic_load(&stream_mode) == HOST_AUDIO) {
            xStreamBufferReset(playback_pcm);
            // The forced silence after a flush is an intentional interrupt,
            // not an underrun.
            atomic_store(&last_play_ms, (int)(esp_timer_get_time() / 1000) - 1000);
            notice("FLUSH_OK");
        }
    } else if (type == LIST_BONDS && size == 0) {
        board_log("list bonds requested");
        send_bond_list();
    } else if (type == DUMP_LOG && size == 0) {
        board_log("dump log requested");
        dump_log_ring();
    } else if (type == CLEAR_BONDS && size == 0) {
        board_log("clear bonds requested");
        disarm(phone);
        if (phone->connected) {
            esp_hf_client_disconnect(phone->peer);
        }
        esp_bd_addr_t peers[MAX_BONDS];
        int count = esp_bt_gap_get_bond_device_num();
        if (count < 0) {
            count = 0;
        }
        if (count > MAX_BONDS) {
            count = MAX_BONDS;
        }
        if (count > 0 && esp_bt_gap_get_bond_device_list(&count, peers) != ESP_OK) {
            count = 0;
        }
        int removed = 0;
        for (int i = 0; i < count; ++i) {
            if (esp_bt_gap_remove_bond_device(peers[i]) == ESP_OK) {
                ++removed;
            }
        }
        bond_cursor = 0;
        nvs_handle_t handle;
        if (nvs_open("phone", NVS_READWRITE, &handle) == ESP_OK) {
            nvs_erase_key(handle, "peer");
            nvs_commit(handle);
            nvs_close(handle);
        }
        char text[32];
        snprintf(text, sizeof(text), "BONDS_CLEARED %d", removed);
        notice(text);
    }
}

static void parse_serial(phone_t *phone, const uint8_t *bytes, size_t length)
{
    static uint8_t frame[HEADER_SIZE + MAX_PAYLOAD];
    static size_t used;
    static size_t total = HEADER_SIZE;

    for (size_t index = 0; index < length; ++index) {
        const uint8_t byte = bytes[index];
        if (used < sizeof(magic) && byte != magic[used]) {
            if (used > 0) {
                atomic_fetch_add(&serial_resyncs, 1);
            }
            used = byte == magic[0] ? 1 : 0;
            frame[0] = magic[0];
            continue;
        }
        frame[used++] = byte;
        if (used == HEADER_SIZE) {
            size_t payload = frame[sizeof(magic) + 1] | (frame[sizeof(magic) + 2] << 8);
            if (payload > MAX_PAYLOAD) {
                used = 0;
                continue;
            }
            total = HEADER_SIZE + payload;
        }
        if (used >= HEADER_SIZE && used == total) {
            handle_serial(phone, frame[sizeof(magic)], frame + HEADER_SIZE, total - HEADER_SIZE);
            used = 0;
        }
    }
}

static void bluetooth_init(void)
{
    ESP_ERROR_CHECK(nvs_flash_init());
    ESP_ERROR_CHECK(esp_bt_controller_mem_release(ESP_BT_MODE_BLE));
    esp_bt_controller_config_t config = BT_CONTROLLER_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_bt_controller_init(&config));
    ESP_ERROR_CHECK(esp_bt_controller_enable(ESP_BT_MODE_CLASSIC_BT));
    ESP_ERROR_CHECK(esp_bluedroid_init());
    ESP_ERROR_CHECK(esp_bluedroid_enable());

    ESP_ERROR_CHECK(esp_bt_gap_set_device_name("LyraT Phone Assistant"));
    esp_bt_io_cap_t capability = ESP_BT_IO_CAP_NONE;
    ESP_ERROR_CHECK(esp_bt_gap_set_security_param(ESP_BT_SP_IOCAP_MODE, &capability,
                                                sizeof(capability)));
    esp_bt_cod_t device_class = {
        .major = ESP_BT_COD_MAJOR_DEV_AV,
        .minor = 0x08,  // Hands-Free device class.
        .service = ESP_BT_COD_SRVC_AUDIO | ESP_BT_COD_SRVC_TELEPHONY,
    };
    ESP_ERROR_CHECK(esp_bt_gap_set_cod(device_class, ESP_BT_SET_COD_ALL));
    ESP_ERROR_CHECK(esp_hf_client_register_callback(on_hfp_event));
    ESP_ERROR_CHECK(esp_hf_client_init());
    ESP_ERROR_CHECK(esp_bt_gap_set_scan_mode(ESP_BT_CONNECTABLE, ESP_BT_GENERAL_DISCOVERABLE));
    load_last_peer_index();
    board_log("bluetooth initialized, bond_cursor=%d", bond_cursor);
}

void app_main(void)
{
    log_mutex = xSemaphoreCreateMutex();
    events = xQueueCreate(24, sizeof(hfp_event_t));
    captured_pcm = xStreamBufferCreate(8192, 1);
    playback_pcm = xStreamBufferCreate(16384, 1);
    configASSERT(log_mutex && events && captured_pcm && playback_pcm);
    board_log("boot reset_reason=%d log_ring=%d", (int)esp_reset_reason(), LOG_BUFFER_SIZE);

    ESP_ERROR_CHECK(uart_driver_install(UART_NUM_0, 8192, 8192, 0, NULL, 0));
    ESP_ERROR_CHECK(uart_set_baudrate(UART_NUM_0, SERIAL_BAUD));
    bluetooth_init();
    board_log("firmware ready");

    phone_t phone = { 0 };
    uint8_t bytes[MAX_PAYLOAD];
    while (true) {
        int count = uart_read_bytes(UART_NUM_0, bytes, sizeof(bytes), pdMS_TO_TICKS(10));
        if (count > 0) {
            parse_serial(&phone, bytes, count);
        }
        int64_t now = esp_timer_get_time() / 1000;
        hfp_event_t event;
        while (xQueueReceive(events, &event, 0)) {
            update_call(&phone, &event, now);
        }
        service_call(&phone, now);
        if (atomic_load(&streaming) && !phone.audio_reported && atomic_load(&board_audio_received)) {
            phone.audio_reported = true;
            send_frame(BOARD_AUDIO, NULL, 0);
        }
        size_t captured = xStreamBufferReceive(captured_pcm, bytes, sizeof(bytes), 0);
        if (captured && atomic_load(&streaming)) {
            send_frame(CAPTURE, bytes, captured);
        }
    }
}
