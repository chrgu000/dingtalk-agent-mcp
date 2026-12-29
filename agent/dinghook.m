// dinghook.m - injected into the isolated DingTalk copy.
// Exposes a local Unix socket that can send text messages through the app's
// own DTMojoMessageService. Run the app with the fake-home homehook too.
#import <Foundation/Foundation.h>
#import <AppKit/AppKit.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <dispatch/dispatch.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/stat.h>
#include <unistd.h>
#include <pthread.h>
#include <stdio.h>
#include <string.h>
#include <errno.h>

static char g_agent_dir[512] = "/tmp/dingtalk-agent";
static char g_sock_path[600];
static char g_log_path[600];

static void dlog(NSString *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    NSString *s = [[NSString alloc] initWithFormat:fmt arguments:ap];
    va_end(ap);
    NSString *line = [NSString stringWithFormat:@"[%@] %@\n", [NSDate date], s];
    FILE *f = fopen(g_log_path, "a");
    if (f) { fputs(line.UTF8String, f); fclose(f); }
}

static NSString *b64encode(const unsigned char *data, size_t len) {
    NSData *d = [NSData dataWithBytes:data length:len];
    return [d base64EncodedStringWithOptions:0];
}

static NSData *b64decode(NSString *s) {
    return [[NSData alloc] initWithBase64EncodedString:s options:0];
}

static NSString *send_text_via_app(NSString *text, NSString *cid, int *out_ok) {
    __block NSString *desc = @"no completion";
    __block int ok = 0;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);

    dispatch_async(dispatch_get_main_queue(), ^{
        @try {
            Class cls = objc_getClass("DTMojoMessageService");
            if (!cls) {
                desc = @"class DTMojoMessageService not found";
                dispatch_semaphore_signal(sem);
                return;
            }
            SEL sharedSel = sel_registerName("sharedService");
            id svc = ((id (*)(id, SEL))objc_msgSend)((id)cls, sharedSel);
            if (!svc) {
                desc = @"sharedService is nil";
                dispatch_semaphore_signal(sem);
                return;
            }
            NSString *cidCopy = [cid copy];
            NSString *textCopy = [text copy];
            __block BOOL finished = NO;
            void (^cb)(id) = ^(id result) {
                if (finished) return;
                finished = YES;
                if (result && [result isKindOfClass:[NSError class]]) {
                    NSError *e = (NSError *)result;
                    ok = 0;
                    desc = [NSString stringWithFormat:@"NSError domain=%@ code=%ld desc=%@ info=%@",
                            e.domain, (long)e.code, e.localizedDescription, e.userInfo];
                } else {
                    ok = 1;
                    desc = result ? [result description] : @"success(nil)";
                }
                dispatch_semaphore_signal(sem);
            };
            SEL sendSel = sel_registerName("sendTextMessage:withCid:completionHandler:");
            ((void (*)(id, SEL, id, id, id))objc_msgSend)(svc, sendSel, textCopy, cidCopy, cb);
            dlog(@"invoked sendTextMessage cid=%@ textLen=%lu", cidCopy, (unsigned long)textCopy.length);
        } @catch (NSException *e) {
            desc = [NSString stringWithFormat:@"exception %@", e];
            dispatch_semaphore_signal(sem);
        }
    });

    long r = dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(20 * NSEC_PER_SEC)));
    if (r != 0) {
        desc = @"timeout waiting for completion";
        ok = 0;
    }
    *out_ok = ok;
    dlog(@"send cid=%@ ok=%d desc=%@", cid, ok, desc);
    return desc;
}

static void collect_webviews(NSView *v, NSMutableArray *out) {
    if (!v) return;
    if ([v respondsToSelector:@selector(evaluateJavaScript:completionHandler:)]) {
        [out addObject:v];
    }
    for (NSView *sub in [v subviews]) collect_webviews(sub, out);
}

static NSString *eval_js_in_webviews(NSString *js, NSString *urlFilter, NSString **outInfo) {
    __block NSString *result = nil;
    __block NSString *info = @"";
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_main_queue(), ^{
        @try {
            NSMutableArray *views = [NSMutableArray array];
            for (NSWindow *w in [NSApp windows]) {
                collect_webviews([w contentView], views);
            }
            NSMutableArray *matched = [NSMutableArray array];
            for (id v in views) {
                NSString *u = @"";
                @try {
                    if ([v respondsToSelector:@selector(URL)]) {
                        id url = [v performSelector:@selector(URL)];
                        if (url) u = [url description];
                    }
                } @catch (NSException *e) {}
                if (urlFilter.length == 0 || [u containsString:urlFilter]) {
                    [matched addObject:v];
                }
                info = [info stringByAppendingFormat:@"%@ %@\n", NSStringFromClass([v class]), u];
            }
            if (matched.count > 0) {
                __block NSInteger pending = (NSInteger)matched.count;
                NSMutableArray *results = [NSMutableArray array];
                for (NSUInteger i = 0; i < matched.count; i++) {
                    id v = matched[i];
                    id handler = ^(id r, NSError *err) {
                        @synchronized (results) {
                            if (r) [results addObject:[r description]];
                            else if (err) [results addObject:[NSString stringWithFormat:@"ERR:%@", err]];
                            else [results addObject:@"nil"];
                            pending -= 1;
                            if (pending == 0) {
                                result = [results componentsJoinedByString:@" | "];
                                dispatch_semaphore_signal(sem);
                            }
                        }
                    };
                    ((void (*)(id, SEL, id, id))objc_msgSend)(v, sel_registerName("evaluateJavaScript:completionHandler:"), js, handler);
                }
            } else {
                result = @"NO_MATCHING_WEBVIEW";
                dispatch_semaphore_signal(sem);
            }
        } @catch (NSException *e) {
            result = [NSString stringWithFormat:@"EXC:%@", e];
            dispatch_semaphore_signal(sem);
        }
    });
    if (dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(15 * NSEC_PER_SEC))) != 0) {
        result = @"TIMEOUT";
    }
    if (outInfo) *outInfo = info;
    return result ?: @"";
}

static void handle_client(int fd) {
    char buf[131072];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    if (n <= 0) return;
    buf[n] = 0;
    while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = 0;
    NSString *line = [NSString stringWithUTF8String:buf];
    NSArray *parts = [line componentsSeparatedByString:@"\t"];
    NSString *resp = @"ERR\tunknown-command";
    if (parts.count >= 1 && [parts[0] isEqualToString:@"PING"]) {
        resp = @"PONG";
    } else if (parts.count >= 1 && [parts[0] isEqualToString:@"LISTWEBVIEWS"]) {
        NSString *info = nil;
        NSString *r = eval_js_in_webviews(@"location.href", @"", &info);
        NSData *d = [[info stringByAppendingFormat:@"RESULT:%@\n", r] dataUsingEncoding:NSUTF8StringEncoding];
        resp = [NSString stringWithFormat:@"OK\t%@", b64encode(d.bytes, d.length)];
    } else if (parts.count >= 2 && [parts[0] isEqualToString:@"EVALJS"]) {
        NSData *jsD = b64decode(parts[1]);
        NSString *js = [[NSString alloc] initWithData:jsD encoding:NSUTF8StringEncoding];
        NSString *filter = @"";
        if (parts.count >= 3) {
            NSData *fD = b64decode(parts[2]);
            filter = [[NSString alloc] initWithData:fD encoding:NSUTF8StringEncoding] ?: @"";
        }
        NSString *info = nil;
        NSString *r = eval_js_in_webviews(js, filter, &info);
        NSData *d = [r dataUsingEncoding:NSUTF8StringEncoding];
        resp = [NSString stringWithFormat:@"OK\t%@", b64encode(d.bytes, d.length)];
        dlog(@"EVALJS filter=%@ result=%@", filter, r);
    } else if (parts.count >= 7 && [parts[0] isEqualToString:@"DOWNLOAD"]) {
        NSData *sidD = b64decode(parts[1]);
        NSData *fidD = b64decode(parts[2]);
        NSData *pathD = b64decode(parts[3]);
        NSData *nameD = b64decode(parts[4]);
        NSData *destD = b64decode(parts[5]);
        NSData *cidD = b64decode(parts[6]);
        NSString *sid = [[NSString alloc] initWithData:sidD encoding:NSUTF8StringEncoding];
        NSString *fid = [[NSString alloc] initWithData:fidD encoding:NSUTF8StringEncoding];
        NSString *path = [[NSString alloc] initWithData:pathD encoding:NSUTF8StringEncoding];
        NSString *fileName = [[NSString alloc] initWithData:nameD encoding:NSUTF8StringEncoding];
        NSString *destPath = [[NSString alloc] initWithData:destD encoding:NSUTF8StringEncoding];
        NSString *cid = [[NSString alloc] initWithData:cidD encoding:NSUTF8StringEncoding];
        dispatch_async(dispatch_get_main_queue(), ^{
            @try {
                Class cls = objc_getClass("DTMojoDownloadService");
                SEL sharedSel = sel_registerName("sharedService");
                id svc = ((id (*)(id, SEL))objc_msgSend)((id)cls, sharedSel);
                SEL getUrlSel = sel_registerName("getSpaceURLWithSpaceId:fid:path:");
                id url = ((id (*)(id, SEL, id, id, id))objc_msgSend)((id)cls, getUrlSel, sid, fid, path);
                dlog(@"DOWNLOAD url=%@ dest=%@", url, destPath);
                NSDictionary *opt = @{@"conversationId": cid ?: @"", @"messageId": @0,
                                      @"fileId": fid ?: @"", @"spaceId": sid ?: @""};
                void (^h1)(void) = ^{ dlog(@"DOWNLOAD createTask cb"); };
                void (^h2)(void) = ^{ dlog(@"DOWNLOAD completion cb"); };
                SEL createSel = sel_registerName("createTaskWithUrl:option:fileName:destPath:createTaskHandler:downloadCompletionHandler:");
                ((void (*)(id, SEL, id, id, id, id, id, id))objc_msgSend)(svc, createSel, url, opt, fileName, destPath, h1, h2);
                dlog(@"DOWNLOAD createTask invoked");
            } @catch (NSException *e) {
                dlog(@"DOWNLOAD exception %@", e);
            }
        });
        resp = @"OK\tstarted";
    } else if (parts.count >= 4 && [parts[0] isEqualToString:@"GETURL"]) {
        NSData *sidD = b64decode(parts[1]);
        NSData *fidD = b64decode(parts[2]);
        NSData *pathD = b64decode(parts[3]);
        NSString *sid = [[NSString alloc] initWithData:sidD encoding:NSUTF8StringEncoding];
        NSString *fid = [[NSString alloc] initWithData:fidD encoding:NSUTF8StringEncoding];
        NSString *path = [[NSString alloc] initWithData:pathD encoding:NSUTF8StringEncoding];
        Class cls = objc_getClass("DTMojoDownloadService");
        SEL getUrlSel = sel_registerName("getSpaceURLWithSpaceId:fid:path:");
        id url = ((id (*)(id, SEL, id, id, id))objc_msgSend)((id)cls, getUrlSel, sid, fid, path);
        NSString *us = url ? [url description] : @"";
        NSData *ud = [us dataUsingEncoding:NSUTF8StringEncoding];
        resp = [NSString stringWithFormat:@"OK\t%@", b64encode(ud.bytes, ud.length)];
        dlog(@"GETURL sid=%@ fid=%@ path=%@ => %@", sid, fid, path, us);
    } else if (parts.count >= 3 && [parts[0] isEqualToString:@"SEND"]) {
        NSData *cidData = b64decode(parts[1]);
        NSData *textData = b64decode(parts[2]);
        NSString *cid = [[NSString alloc] initWithData:cidData encoding:NSUTF8StringEncoding];
        NSString *text = [[NSString alloc] initWithData:textData encoding:NSUTF8StringEncoding];
        if (!cid || !text) {
            resp = [@"ERR\t" stringByAppendingString:b64encode((const unsigned char *)"bad base64/utf8", 16)];
        } else {
            int ok = 0;
            NSString *desc = send_text_via_app(text, cid, &ok);
            NSData *dd = [desc dataUsingEncoding:NSUTF8StringEncoding];
            resp = [NSString stringWithFormat:@"%@\t%@", ok ? @"OK" : @"ERR",
                    b64encode(dd.bytes, dd.length)];
        }
    }
    NSData *out = [resp dataUsingEncoding:NSUTF8StringEncoding];
    (void)write(fd, out.bytes, out.length);
    (void)write(fd, "\n", 1);
}

static void *server_thread(void *arg) {
    (void)arg;
    @autoreleasepool {
        unlink(g_sock_path);
        int srv = socket(AF_UNIX, SOCK_STREAM, 0);
        if (srv < 0) { dlog(@"socket failed errno=%d", errno); return NULL; }
        struct sockaddr_un addr;
        memset(&addr, 0, sizeof(addr));
        addr.sun_family = AF_UNIX;
        strncpy(addr.sun_path, g_sock_path, sizeof(addr.sun_path) - 1);
        if (bind(srv, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
            dlog(@"bind failed errno=%d", errno);
            close(srv);
            return NULL;
        }
        chmod(g_sock_path, 0600);
        if (listen(srv, 16) < 0) { dlog(@"listen failed errno=%d", errno); close(srv); return NULL; }
        dlog(@"control socket listening at %s", g_sock_path);
        for (;;) {
            int c = accept(srv, NULL, NULL);
            if (c < 0) { if (errno == EINTR) continue; break; }
            @autoreleasepool { handle_client(c); }
            close(c);
        }
    }
    return NULL;
}

__attribute__((constructor))
static void dinghook_init(void) {
    const char *dir = getenv("DING_AGENT_DIR");
    if (dir && *dir) {
        strncpy(g_agent_dir, dir, sizeof(g_agent_dir) - 1);
        g_agent_dir[sizeof(g_agent_dir) - 1] = 0;
    }
    snprintf(g_sock_path, sizeof(g_sock_path), "%s/agent.%d.sock", g_agent_dir, (int)getpid());
    snprintf(g_log_path, sizeof(g_log_path), "%s/send.log", g_agent_dir);
    dlog(@"dinghook loaded pid=%d sock=%s", getpid(), g_sock_path);
    pthread_t th;
    if (pthread_create(&th, NULL, server_thread, NULL) == 0) {
        pthread_detach(th);
    } else {
        dlog(@"pthread_create failed");
    }
}
