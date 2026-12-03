// SPDX-License-Identifier: GPL-3.0-only
/*
 * KPipeWire 6.6 opens libx264 with a 1/1000 time base but no frame rate.
 * libx264 consequently advertises H.264 Level 6.2 even for this phone's
 * 2400x1080 desktop. Some supported RDP clients reject that SPS with a
 * bitstream error. Give libx264 a conventional level before it opens the
 * software encoder. The shim deliberately does nothing for hardware encoders.
 *
 * FreeRDP 3.33 enables Extended Security by default. KRDP 6.6 disables NLA,
 * but multiple Windows clients still send the NLA/Extended Security probe and
 * fail before the TLS logon path can run. The same shim enables standard NLA,
 * disables the other server security modes, and points NLA at the runtime SAM
 * file generated from the desktop credential. This lets Windows prompt for and
 * validate the account before the RDP session starts.
 *
 * This file needs no link-time libc dependency; the running server supplies
 * getenv and dlsym while the shared object is loaded through LD_PRELOAD.
 */

typedef void *(*find_encoder_fn)(const char *);
typedef int (*open_fn)(void *, const void *, void *);
typedef int (*dict_set_int_fn)(void **, const char *, long long, int);
typedef int (*set_bool_fn)(void *, unsigned int, int);
typedef int (*set_string_fn)(void *, unsigned int, const char *);

extern void *dlsym(void *handle, const char *name);
extern char *getenv(const char *name);

#define RTLD_NEXT ((void *)-1L)
#define LIBX264_LEVEL_5_1 51

#define FREERDP_RDP_SECURITY 1087U
#define FREERDP_TLS_SECURITY 1088U
#define FREERDP_NLA_SECURITY 1089U
#define FREERDP_EXT_SECURITY 1091U
#define FREERDP_NTLM_SAM_FILE 1103U

static _Thread_local int next_open_is_libx264;

static int equals_libx264(const char *name)
{
    const char *expected = "libx264";

    if (!name)
        return 0;
    while (*name && *expected && *name == *expected)
    {
        ++name;
        ++expected;
    }
    return *name == '\0' && *expected == '\0';
}

__attribute__((visibility("default")))
void *avcodec_find_encoder_by_name(const char *name)
{
    static find_encoder_fn real_find_encoder;
    void *encoder;

    if (!real_find_encoder)
        real_find_encoder = (find_encoder_fn)dlsym(RTLD_NEXT, "avcodec_find_encoder_by_name");
    encoder = real_find_encoder ? real_find_encoder(name) : (void *)0;
    next_open_is_libx264 = encoder && equals_libx264(name);
    return encoder;
}

__attribute__((visibility("default")))
int avcodec_open2(void *context, const void *codec, void *options)
{
    static open_fn real_open;
    static dict_set_int_fn real_dict_set_int;

    if (!real_open)
        real_open = (open_fn)dlsym(RTLD_NEXT, "avcodec_open2");
    if (next_open_is_libx264 && options)
    {
        if (!real_dict_set_int)
            real_dict_set_int = (dict_set_int_fn)dlsym(RTLD_NEXT, "av_dict_set_int");
        if (real_dict_set_int)
            (void)real_dict_set_int((void **)options, "level", LIBX264_LEVEL_5_1, 0);
    }
    next_open_is_libx264 = 0;
    return real_open ? real_open(context, codec, options) : -1;
}

__attribute__((visibility("default")))
int freerdp_settings_set_bool(void *settings, unsigned int id, int value)
{
    static set_bool_fn real_set_bool;
    static set_string_fn real_set_string;
    const char *sam_file = getenv("PSYCHE_KRDP_SAM_FILE");

    if (!real_set_bool)
        real_set_bool = (set_bool_fn)dlsym(RTLD_NEXT, "freerdp_settings_set_bool");
    if (!real_set_string)
        real_set_string = (set_string_fn)dlsym(RTLD_NEXT, "freerdp_settings_set_string");
    if (!real_set_bool || !real_set_string)
        return 0;

    if (id == FREERDP_RDP_SECURITY || id == FREERDP_TLS_SECURITY ||
        id == FREERDP_EXT_SECURITY)
        value = 0;
    else if (id == FREERDP_NLA_SECURITY)
    {
        if (!sam_file || !*sam_file)
            return 0;
        if (!real_set_string(settings, FREERDP_NTLM_SAM_FILE, sam_file))
            return 0;
        value = 1;
    }
    return real_set_bool(settings, id, value);
}
