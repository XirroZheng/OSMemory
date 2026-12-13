/* Single-threaded libpcp client. Only the two private Linux DSOs are loaded. */
#include <pcp/pmapi.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void check(int rc) {
    if (rc < 0) {
        fprintf(stderr, "%s\n", pmErrStr(rc));
        exit(1);
    }
}

static void local(const char *spec) {
    const char *message = pmSpecLocalPMDA(spec);
    if (message) {
        fprintf(stderr, "%s\n", message);
        exit(1);
    }
}

static void quote(const char *s) {
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p < 32) printf("\\u%04x", *p);
        else {
            if (*p == '"' || *p == '\\') putchar('\\');
            putchar(*p);
        }
    }
    putchar('"');
}

static void describe(const char *name) {
    pmID id;
    pmDesc desc;
    if (pmLookupName(1, &name, &id) != 1 || pmLookupDesc(id, &desc) < 0)
        return;
    printf("{\"name\":");
    quote(name);
    printf(",\"pmid\":");
    quote(pmIDStr(id));
    printf(",\"unit\":");
    quote(pmUnitsStr(&desc.units));
    printf(",\"kind\":");
    quote(pmSemStr(desc.sem));
    printf(",\"type\":");
    quote(pmTypeStr(desc.type));
    printf(",\"indom\":");
    quote(pmInDomStr(desc.indom));
    puts("}");
}

/* Instance IDs are local to a domain. Resolve their names once per fetch. */
struct instance {
    pmInDom domain;
    int id;
    char *name;
    struct instance *next;
};

static struct instance *cache[1024];

static const char *instance_name(pmInDom domain, int id) {
    unsigned slot = (domain * 31u + (unsigned)id) % 1024;
    for (struct instance *p = cache[slot]; p; p = p->next)
        if (p->domain == domain && p->id == id)
            return p->name;
    struct instance *entry = calloc(1, sizeof(*entry));
    if (!entry) exit(1);
    entry->domain = domain;
    entry->id = id;
    if (pmNameInDom(domain, id, &entry->name) < 0)
        entry->name = NULL;
    entry->next = cache[slot];
    cache[slot] = entry;
    return entry->name;
}

static void print_value(pmValueSet *set, int pos, int type) {
    pmAtomValue v;
    if (pmExtractValue(set->valfmt, &set->vlist[pos], type, &v, type) < 0) {
        printf("null");
        return;
    }
    switch (type) {
        case PM_TYPE_32: printf("%d", v.l); break;
        case PM_TYPE_U32: printf("%u", v.ul); break;
        case PM_TYPE_64: printf("%lld", (long long)v.ll); break;
        case PM_TYPE_U64: printf("%llu", (unsigned long long)v.ull); break;
        case PM_TYPE_FLOAT:
            if (isfinite(v.f)) printf("%.9g", v.f);
            else printf("null");
            break;
        case PM_TYPE_DOUBLE:
            if (isfinite(v.d)) printf("%.17g", v.d);
            else printf("null");
            break;
        case PM_TYPE_STRING:
            quote(v.cp);
            free(v.cp);
            break;
        default: printf("null");
    }
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    local("clear");
    local("add,60,linux/pmda_linux.so,linux_init");
    local("add,3,proc/pmda_proc.so,proc_init");
    check(pmLoadASCIINameSpace("pmns", 1));
    int ctx = pmNewContext(PM_CONTEXT_LOCAL, NULL);
    check(ctx);
    if (strcmp(argv[1], "--describe") == 0) {
        check(pmTraversePMNS("", describe));
    } else {
        int count = argc - 1;
        const char **names = (const char **)(argv + 1);
        pmID *ids = calloc(count, sizeof(pmID));
        pmDesc *descs = calloc(count, sizeof(pmDesc));
        pmResult *result = NULL;
        if (!ids || !descs) return 1;
        if (pmLookupName(count, names, ids) != count) return 2;
        check(pmLookupDescs(count, ids, descs));
        check(pmFetch(count, ids, &result));
        for (int i = 0; i < count; i++) {
            pmValueSet *set = result->vset[i];
            pmDesc *desc = &descs[i];
            printf("{\"name\":");
            quote(names[i]);
            printf(",\"status\":%d,\"samples\":[", set->numval);
            for (int j = 0; j < set->numval; j++) {
                if (j) putchar(',');
                printf("{\"labels\":{");
                if (desc->indom != PM_INDOM_NULL) {
                    int inst = set->vlist[j].inst;
                    const char *name = instance_name(desc->indom, inst);
                    printf("\"instance\":\"%d\"", inst);
                    if (name) {
                        printf(",\"name\":");
                        quote(name);
                    }
                }
                printf("},\"value\":");
                print_value(set, j, desc->type);
                putchar('}');
            }
            puts("]}");
        }
        for (size_t i = 0; i < 1024; i++) {
            while (cache[i]) {
                struct instance *p = cache[i];
                cache[i] = p->next;
                free(p->name);
                free(p);
            }
        }
        pmFreeResult(result);
        free(descs);
        free(ids);
    }
    pmDestroyContext(ctx);
    return 0;
}
