idf_component_register(SRCS "phone_assistant.c" INCLUDE_DIRS "."
    PRIV_REQUIRES bt esp_driver_uart esp_timer nvs_flash)
