// Fixed-response, open-loop Redis GET workload over a private Unix socket.
// Usage: load background COUNTER | load SOCKET COUNTER RATE BURST SEED SECONDS
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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
int main(int argc, char **argv) {
    if (argc == 3 && !strcmp(argv[1], "background")) compute(counter(argv[2]));
    if (argc != 7) return 2;
    volatile uint64_t *work = counter(argv[2]);
    int rate = atoi(argv[3]), burst = atoi(argv[4]), secs = atoi(argv[6]);
    unsigned seed = strtoul(argv[5], NULL, 10);
    if (rate < 5 || rate > 1000000 || rate % 5 || secs < 1 || secs > 60) return 2;
    int n = rate * secs, cycle = rate / 5;
    const char prefix[] = "*2\r\n$3\r\nGET\r\n$5\r\n";
    enum { REQ = sizeof(prefix)-1+7, RESP = 264 };
    char *req = malloc((size_t)n * REQ + 1), reply[RESP], buf[65536];
    int64_t *plan = calloc(n,8), *lag = calloc(n,8), *lat = calloc(n,8), *wire = calloc(n,8);
    check(req && plan && lag && lat && wire, "memory");
    memcpy(reply,"$256\r\n",6);
    memset(reply+6,'x',256);
    memcpy(reply+262,"\r\n",2);
    for (int i=0; i<n; ++i) {
        snprintf(req+(size_t)i*REQ,REQ+1,"%s%05u\r\n",prefix,rand_r(&seed)%100000);
        double u = (i%cycle)/(double)cycle;
        if (burst) u = u < .6 ? u/3 : .2+(u-.6)*2;
        plan[i] = (i/cycle)*200000000LL + (int64_t)(u*200000000);
    }
    int fd = socket(AF_UNIX,SOCK_STREAM,0);
    struct sockaddr_un a = {.sun_family=AF_UNIX};
    check(strlen(argv[1]) < sizeof a.sun_path, "socket path");
    strcpy(a.sun_path,argv[1]);
    check(!connect(fd,(struct sockaddr *)&a,sizeof a), "connect");
    check(!fcntl(fd,F_SETFL,O_NONBLOCK), "nonblocking");
    int due=0, sent=0, done=0, late=0, k=0;
    size_t written=0, received=0;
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
        if (written<(size_t)due*REQ) {
            ssize_t m=send(fd,req+written,(size_t)due*REQ-written,MSG_NOSIGNAL);
            if (m<0) check(errno==EAGAIN,"send");
            else {
                written+=m;
                int64_t when=now()-start;
                while (sent<(int)(written/REQ)) {
                    lag[sent]=when-plan[sent];
                    ++sent;
                }
            }
        }
        if (done<n) {
            ssize_t m=recv(fd,buf,sizeof buf,0);
            if (m<=0) check(m<0 && errno==EAGAIN,"recv");
            else {
                int64_t when=now()-start;
                size_t pos=0;
                while (pos<(size_t)m) {
                    size_t len=RESP-received%RESP;
                    if (len>m-pos) len=m-pos;
                    check(!memcmp(buf+pos,reply+received%RESP,len),"bad reply");
                    received+=len; pos+=len;
                }
                while (done<(int)(received/RESP)) {
                    check(done<sent,"unsolicited reply");
                    lat[done]=when-plan[done];
                    wire[done]=lat[done]-lag[done];
                    late+=lat[done]>100000000;
                    ++done;
                }
                continue;
            }
        }
        int64_t next=k<10*secs ? tick : t+10000000;
        if (due<n && next>plan[due]) next=plan[due];
        int64_t wait=next-(now()-start);
        if (wait>0) {
            struct timespec tm={0,wait};
            struct pollfd p={fd,POLLIN | (written<(size_t)due*REQ ? POLLOUT : 0),0};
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
