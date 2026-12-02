// SPDX-License-Identifier: GPL-3.0-only
/*
 * KPipeWire 6.6 opens libx264 with a 1/1000 time base but no frame rate.
 * libx264 consequently advertises H.264 Level 6.2 even for this phone's
 * 2400x1080 desktop. Some supported RDP clients reject that SPS with a
 * bitstream error. Give libx264 a conventional level before it opens the
 * software encoder. The shim deliberately does nothing for hardware encoders.
 *
 * This file has no libc dependencies so it can be built as a self-contained
 * AArch64 shared object and used through LD_PRELOAD.
 */

typedef void *(*find_encoder_fn)(const char *);
typedef int (*open_fn)(void *, const void *, void *);
typedef int (*dict_set_int_fn)(void **, const char *, long long, int);

extern void *dlsym(void *handle, const char *name);

#define RTLD_NEXT ((void *)-1L)
#define LIBX264_LEVEL_5_1 51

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
