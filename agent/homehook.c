// Dynamic fake-home interposer for the isolated DingTalk test copy.
// Reads DING_FAKE_HOME; redirects getpwuid/getpwuid_r/getpwnam/getpwnam_r
// for the current user so Foundation NSHomeDirectory() points to it.
#include <pwd.h>
#include <unistd.h>
#include <string.h>
#include <stdlib.h>

static const char *fake_home(void) {
    const char *h = getenv("DING_FAKE_HOME");
    if (h && *h) return h;
    h = getenv("HOME");
    return h ? h : "/tmp";
}

static const char *user_name(void) {
    const char *u = getenv("USER");
    return (u && *u) ? u : "user";
}

static void fill(struct passwd *pw, char *buf, size_t buflen, struct passwd **res) {
    const char *name = user_name();
    const char *home = fake_home();
    const char *shell = "/bin/zsh";
    if (!buf || buflen < (strlen(name) + strlen(home) + strlen(shell) + 32)) {
        if (res) *res = NULL;
        return;
    }
    char *p = buf;
    strcpy(p, name); pw->pw_name = p; p += strlen(p) + 1;
    pw->pw_passwd = p; *p++ = 'x'; *p++ = 0;
    pw->pw_uid = getuid();
    pw->pw_gid = getgid();
    strcpy(p, name); pw->pw_gecos = p; p += strlen(p) + 1;
    strcpy(p, home); pw->pw_dir = p; p += strlen(p) + 1;
    strcpy(p, shell); pw->pw_shell = p;
    if (res) *res = pw;
}

static int my_getpwuid_r(uid_t uid, struct passwd *pw, char *buf, size_t len, struct passwd **res) {
    if (uid != getuid()) { if (res) *res = NULL; return 0; }
    fill(pw, buf, len, res);
    return 0;
}

static struct passwd *my_getpwuid(uid_t uid) {
    if (uid != getuid()) return NULL;
    static struct passwd pw;
    static char buf[1024];
    struct passwd *res = NULL;
    fill(&pw, buf, sizeof(buf), &res);
    return res;
}

static int my_getpwnam_r(const char *name, struct passwd *pw, char *buf, size_t len, struct passwd **res) {
    if (name && strcmp(name, user_name()) == 0) { fill(pw, buf, len, res); return 0; }
    if (res) *res = NULL;
    return 0;
}

static struct passwd *my_getpwnam(const char *name) {
    if (name && strcmp(name, user_name()) == 0) return my_getpwuid(getuid());
    return NULL;
}

#define DYLD_INTERPOSE(_replacement, _replacee) \
    __attribute__((used)) static struct { const void *replacement; const void *replacee; } \
    _interpose_##_replacee __attribute__((section("__DATA,__interpose"))) = { (const void *)&_replacement, (const void *)&_replacee };

DYLD_INTERPOSE(my_getpwuid, getpwuid)
DYLD_INTERPOSE(my_getpwuid_r, getpwuid_r)
DYLD_INTERPOSE(my_getpwnam, getpwnam)
DYLD_INTERPOSE(my_getpwnam_r, getpwnam_r)
