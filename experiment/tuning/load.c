// Open-loop GET workload over a private Unix socket.
// Usage: load background COUNTER
//        load {redis|memcached|nginx} SOCKET COUNTER RATE BURST SEED SECONDS
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>

static void check(int ok, const char *why) {
    if (!ok) { perror(why); exit(1); }
}
static int64_t now(void) {
    struct timespec t;
    check(clock_gettime(CLOCK_MONOTONIC, &t) == 0, "clock");
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}
static volatile uint64_t *counter(const char *file) {
    int fd = open(file, O_RDWR | O_CREAT, 0600);
    check(fd >= 0 && !ftruncate(fd, 8), "open counter");
    void *p = mmap(NULL, 8, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    check(p != MAP_FAILED, "map");
    close(fd);
    return p;
}
static void compute(volatile uint64_t *p) {
    uint64_t x = 1;
    for (;;) {
        for (int i = 0; i < 4096; ++i) x = 6364136223846793005ULL * x + 1;
        if (x != 0) ++*p;
    }
}
static int compare(const void *a, const void *b) {
    int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
    return (x > y) - (x < y);
}
static double pct(int64_t *a, int n, int percent) {
    return a[((int64_t)n * percent + 99) / 100 - 1] / 1e6;
}

enum { VALUE_SIZE = 256, MAX_HEADER = 4096 };
struct protocol {
    const char *request, *prefix, *suffix;
};
static const struct protocol redis = {"*2\r\n$3\r\nGET\r\n$5\r\n", "$256\r\n", "\r\n"};
static const struct protocol memcached = {"get ", "VALUE 00000 0 256\r\n", "\r\nEND\r\n"};
static const struct protocol nginx = {
    "GET /object HTTP/1.1\r\nHost: localhost\r\nConnection: keep-alive\r\n\r\n", "", ""
};

static void expect(int valid) {
    if (!valid) { fputs("bad or unsolicited reply\n", stderr); exit(1); }
}

// Return zero for a partial frame. Only tokenize once the entire body is here.
static size_t http_header(char *buf, size_t n) {
    char *end = memmem(buf, n, "\r\n\r\n", 4);
    if (!end) { expect(n < MAX_HEADER); return 0; }
    size_t size = end + 4 - buf;
    expect(size <= MAX_HEADER && !memchr(buf, '\0', size));
    if (n < size + VALUE_SIZE) return 0;
    int length = 0;
    char *next;
    for (char *line = buf; line <= end; line = next + 2) {
        next = memmem(line, end + 2 - line, "\r\n", 2);
        *next = '\0';
        if (line == buf) {
            expect(!strcmp(line, "HTTP/1.1 200 OK"));
            continue;
        }
        char *value = strchr(line, ':');
        expect(value && value != line);
        *value++ = '\0';
        value += strspn(value, " \t");
        if (!strcasecmp(line, "Content-Length")) {
            expect(!length && !strcmp(value, "256"));
            length = 1;
        } else if (!strcasecmp(line, "Connection")) {
            expect(!strcasecmp(value, "keep-alive"));
        } else {
            expect(strcasecmp(line, "Transfer-Encoding") && strcasecmp(line, "Content-Encoding"));
        }
    }
    expect(length);
    return size;
}

int main(int argc, char **argv) {
    if (argc == 3 && !strcmp(argv[1], "background")) compute(counter(argv[2]));
    if (argc != 8) return 2;
    const struct protocol *proto;
    if (!strcmp(argv[1], "redis")) proto = &redis;
    else if (!strcmp(argv[1], "memcached")) proto = &memcached;
    else if (!strcmp(argv[1], "nginx")) proto = &nginx;
    else return 2;
    int rate = atoi(argv[4]), burst = atoi(argv[5]), secs = atoi(argv[7]);
    unsigned seed = strtoul(argv[6], NULL, 10);
    if (burst < 0 || burst > 2 || rate < 5 || rate > 1000000 || rate % 5 || secs < 1 || secs > 60) return 2;
    volatile uint64_t *work = counter(argv[3]);
    int n = rate * secs, cycle = rate / 5;
    size_t req_len = strlen(proto->request) + (proto == &nginx ? 0 : 7);
    size_t prefix = strlen(proto->prefix), suffix = strlen(proto->suffix);
    size_t reply_len = prefix + VALUE_SIZE + suffix;
    char *req = malloc(n * req_len + 1), reply[VALUE_SIZE + 32], buf[65536];
    int64_t *plan = calloc(n,8), *lag = calloc(n,8), *lat = calloc(n,8), *wire = calloc(n,8);
    check(req && plan && lag && lat && wire, "memory");
    memcpy(reply, proto->prefix, prefix);
    memset(reply + prefix, 'x', VALUE_SIZE);
    memcpy(reply + prefix + VALUE_SIZE, proto->suffix, suffix);
    for (int i=0; i<n; ++i) {
        char *request = req + i * req_len;
        if (proto == &nginx) memcpy(request, proto->request, req_len);
        else snprintf(request, req_len+1, "%s%05u\r\n", proto->request, rand_r(&seed)%100000);
        double u = (i%cycle)/(double)cycle;
        // Invert each arrival CDF over the same 200 ms period and request count.
        if (burst == 1) u = u < .6 ? u/3 : .2+(u-.6)*2;
        if (burst == 2) u = u < .5 ? u/2 : .25+(u-.5)*1.5;
        plan[i] = (i/cycle)*200000000LL + (int64_t)(u*200000000);
    }
    int fd = socket(AF_UNIX,SOCK_STREAM,0);
    struct sockaddr_un a = {.sun_family=AF_UNIX};
    check(strlen(argv[2]) < sizeof a.sun_path, "socket path");
    strcpy(a.sun_path,argv[2]);
    check(!connect(fd,(struct sockaddr *)&a,sizeof a), "connect");
    check(!fcntl(fd,F_SETFL,O_NONBLOCK), "nonblocking");
    int due=0, sent=0, done=0, late=0, k=0;
    size_t written=0, pending=0;
    uint64_t previous=*work, progress[600];
    int64_t start=now(), t=0, tick=100000000;
    while (done<n || k<10*secs) {
        t=now()-start;
        if (t>(secs+4)*1000000000LL) { fprintf(stderr,"drain timeout\n"); return 3; }
        while (k<10*secs && t>=tick) {
            uint64_t value=*work;
            progress[k++]=value-previous;
            previous=value;
            tick+=100000000;
        }
        while (due<n && plan[due]<=t) ++due;
        if (written < due*req_len) {
            ssize_t m=send(fd,req+written,due*req_len-written,MSG_NOSIGNAL);
            if (m<0) check(errno==EAGAIN,"send");
            else {
                written+=m;
                int64_t when=now()-start;
                while (sent<(int)(written/req_len)) {
                    lag[sent]=when-plan[sent];
                    ++sent;
                }
            }
        }
        if (done<n) {
            ssize_t m=recv(fd,buf+pending,sizeof buf-pending,0);
            if (!m) { fputs("incomplete replies\n", stderr); return 1; }
            if (m<0) check(errno==EAGAIN,"recv");
            else {
                int64_t when=now()-start;
                pending+=m;
                size_t pos=0;
                while (pos<pending) {
                    expect(done<sent);
                    size_t header = 0;
                    if (proto == &nginx) {
                        header = http_header(buf+pos, pending-pos);
                        if (!header) break;
                    }
                    if (pending-pos < header+reply_len) break;
                    if (proto == &memcached)
                        memcpy(reply+6, req+done*req_len+4, 5);
                    expect(!memcmp(buf+pos+header,reply,reply_len));
                    pos+=header+reply_len;
                    lat[done]=when-plan[done];
                    wire[done]=lat[done]-lag[done];
                    late+=lat[done]>100000000;
                    ++done;
                }
                pending-=pos;
                if (pending && pos) memmove(buf,buf+pos,pending);
                continue;
            }
        }
        int64_t next=k<10*secs ? tick : t+10000000;
        if (due<n && next>plan[due]) next=plan[due];
        int64_t wait=next-(now()-start);
        if (wait>0) {
            struct timespec tm={0,wait};
            struct pollfd p={fd,POLLIN | (written<due*req_len ? POLLOUT : 0),0};
            check(ppoll(&p,1,&tm,NULL)>=0 || errno==EINTR,"poll");
        }
    }
    close(fd);
    qsort(lat,n,8,compare); qsort(lag,n,8,compare); qsort(wire,n,8,compare);
    printf("{\"start_ns\":%"PRId64",\"elapsed_s\":%.6f,\"n\":%d,\"late\":%d,"
           "\"p50\":%.6f,\"p95\":%.6f,\"p99\":%.6f,\"send99\":%.6f,"
           "\"wire99\":%.6f,\"max_ms\":%.6f,\"progress\":[",start,t/1e9,n,late,
           pct(lat,n,50),pct(lat,n,95),pct(lat,n,99),pct(lag,n,99),pct(wire,n,99),pct(lat,n,100));
    for (int i=0;i<k;++i) printf("%s%"PRIu64,i?",":"",progress[i]);
    puts("]}");
    return 0;
}
