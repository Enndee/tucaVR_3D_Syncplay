#pragma once
#include <jni.h>
#include <cstdint>

extern "C" int32_t route_mute_callback_confirmed(int64_t, const char*, const char*);
extern "C" int32_t route_mute_armed(int64_t, const char*, const char*);
extern "C" int32_t route_mute_release_after_remote_stop(int64_t, const char*, const char*);
extern "C" int32_t configure_lab_audio(const char*, const char*, const char*, int64_t, const char*, const char*, const char*, int64_t, int32_t);
extern "C" int32_t configure_post_seek_lab_audio(const char*, const char*, const char*, int64_t, const char*, const char*, const char*, int64_t, int32_t);
extern "C" int32_t attach_lab_audio(const char*, int64_t);
extern "C" int32_t arm_live_route_mute(const char*, int64_t, int64_t, const char*, const char*);

static jint armLiveRouteMute(JNIEnv* env, jstring path, jlong request, jlong epoch, jstring session, jstring source) {
    jstring values[] = {path, session, source};
    const char* text[3] = {};
    for (int i = 0; i < 3; ++i) {
        if (!values[i] || !(text[i] = env->GetStringUTFChars(values[i], nullptr))) {
            for (int j = 0; j < i; ++j) env->ReleaseStringUTFChars(values[j], text[j]);
            return 0;
        }
    }
    jint result = arm_live_route_mute(text[0], request, epoch, text[1], text[2]);
    for (int i = 0; i < 3; ++i) env->ReleaseStringUTFChars(values[i], text[i]);
    return result;
}

static jint attachLabAudio(JNIEnv* env, jstring path, jlong request) {
    if (!path) return 0;
    const char* text = env->GetStringUTFChars(path, nullptr);
    if (!text) return 0;
    jint result = attach_lab_audio(text, request);
    env->ReleaseStringUTFChars(path, text);
    return result;
}

static jint configureLabAudio(JNIEnv* env, jstring path, jstring address, jstring token, jlong epoch,
                              jstring session, jstring source, jstring mediaId,
                              jlong mediaGeneration, jint streamIndex, bool postSeek = false) {
    jstring values[] = {path, address, token, session, source, mediaId};
    const char* text[6] = {};
    for (int i = 0; i < 6; ++i) {
        if (!values[i] || !(text[i] = env->GetStringUTFChars(values[i], nullptr))) {
            for (int j = 0; j < i; ++j) env->ReleaseStringUTFChars(values[j], text[j]);
            return 0;
        }
    }
    const jint result = postSeek ? configure_post_seek_lab_audio(text[0], text[1], text[2], epoch, text[3], text[4], text[5], mediaGeneration, streamIndex)
                                 : configure_lab_audio(text[0], text[1], text[2], epoch, text[3], text[4], text[5], mediaGeneration, streamIndex);
    for (int i = 0; i < 6; ++i) env->ReleaseStringUTFChars(values[i], text[i]);
    return result;
}

// Snapshot only, not an authenticated acknowledgement or hardware silence.
static jint routeMuteCallbackStatus(JNIEnv* env, jlong epoch, jstring session, jstring source, bool armed = false) {
    if (epoch <= 0 || !session || !source) return 0;
    const char* sid = env->GetStringUTFChars(session, nullptr);
    if (!sid) return 0;
    const char* src = env->GetStringUTFChars(source, nullptr);
    if (!src) { env->ReleaseStringUTFChars(session, sid); return 0; }
    const jint result = armed ? route_mute_armed(epoch, sid, src) : route_mute_callback_confirmed(epoch, sid, src);
    env->ReleaseStringUTFChars(source, src);
    env->ReleaseStringUTFChars(session, sid);
    return result;
}

// Invoke only after authenticated server code confirmed that this exact route
// has stopped. The native gate still fences the release by epoch/session/source.
static jint releaseRouteMuteAfterRemoteStop(JNIEnv* env, jlong epoch, jstring session, jstring source) {
    if (epoch <= 0 || !session || !source) return 0;
    const char* sid = env->GetStringUTFChars(session, nullptr);
    if (!sid) return 0;
    const char* src = env->GetStringUTFChars(source, nullptr);
    if (!src) { env->ReleaseStringUTFChars(session, sid); return 0; }
    const jint result = route_mute_release_after_remote_stop(epoch, sid, src);
    env->ReleaseStringUTFChars(source, src);
    env->ReleaseStringUTFChars(session, sid);
    return result;
}
