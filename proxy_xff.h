/* Trusted X-Forwarded-For parser; network peer remains authoritative for security. */
#ifndef THTTPD_PROXY_XFF_H
#define THTTPD_PROXY_XFF_H
#include <arpa/inet.h>
#include <netinet/in.h>
#include <string.h>
#include <ctype.h>
/* Accept literal IPv4/IPv6 only, never DNS names or ports. */
static int xff_parse_ip(const char *s, unsigned char out[16], int *family) {
    struct in_addr a4; struct in6_addr a6;
    if (inet_pton(AF_INET, s, &a4) == 1) { memset(out, 0, 16); memcpy(out, &a4, 4); *family=AF_INET; return 1; }
    if (inet_pton(AF_INET6, s, &a6) == 1) {
        if (IN6_IS_ADDR_V4MAPPED(&a6)) { memcpy(out, ((unsigned char*)&a6)+12, 4); memset(out+4,0,12); *family=AF_INET; }
        else { memcpy(out,&a6,16); *family=AF_INET6; }
        return 1;
    }
    return 0;
}
/* Compare only the prefix bits, after normalizing both address families. */
static int xff_cidr_match(const char *ip, const char *cidr) {
    char host[80]; const char *slash; unsigned char addr[16], net[16]; int af,bf,bits,i,limit;
    size_t len; char *end; long prefix;
    slash=strchr(cidr,'/'); len=slash?(size_t)(slash-cidr):strlen(cidr);
    if (!len || len>=sizeof(host)) return 0;
    memcpy(host,cidr,len);host[len]=0;
    if (!xff_parse_ip(ip,addr,&af) || !xff_parse_ip(host,net,&bf) || af!=bf) return 0;
    limit=af==AF_INET?32:128;
    if (slash) { prefix=strtol(slash+1,&end,10); if (end==slash+1 || *end || prefix<0 || prefix>limit) return 0; }
    else prefix=limit;
    bits=(int)prefix;
    for(i=0;i<bits/8;i++) if(addr[i]!=net[i])return 0;
    if(bits%8 && (addr[i] & (0xff << (8-bits%8))) != (net[i] & (0xff << (8-bits%8)))) return 0;
    return 1;
}
/* Trust is configured explicitly; an empty list trusts no proxy. */
static int xff_is_trusted(const char *ip) {
    const char *p=cfg_xff_trusted_proxies; char token[96]; size_t n;
    while(p && *p) {
        while(*p==',' || isspace((unsigned char)*p))p++;
        n=0; while(p[n] && p[n]!=',' && !isspace((unsigned char)p[n]))n++;
        if(n>0 && n<sizeof(token)) {memcpy(token,p,n);token[n]=0;if(xff_cidr_match(ip,token))return 1;}
        p+=n; if(*p && n==0)p++;
    }
    return 0;
}
/* Right-to-left: the first untrusted hop is the defensible client identity. */
static void xff_apply(httpd_conn *hc, const char *header) {
    char chain[4097], peer[64], token[80]; size_t len,end,start,n,delimiter; unsigned char addr[16]; int af;
    if(!cfg_xff_enabled || !header || !*header || hc->forwarded_ip_valid)return;
    len=strlen(header); if(len>4096)return;
    snprintf(peer,sizeof(peer),"%s",httpd_ntoa(&hc->client_addr));
    /* The bundled TLS frontend is not an HTTP-aware proxy. Reject every
     * forwarded address from its reserved transport peer, before consulting
     * administrator CIDRs (including an overly broad loopback CIDR). */
    if (xff_cidr_match(peer, THTTPD_TLS_RELAY_SOURCE)) return;
    if(!xff_is_trusted(peer))return;
    memcpy(chain,header,len+1);end=len;
    while(end) {
        start=end; while(start && chain[start-1]!=',')start--;
        delimiter=start;
        n=end-start;
        while(n && isspace((unsigned char)chain[start])){start++;n--;}
        while(n && isspace((unsigned char)chain[start+n-1]))n--;
        if(!n || n>=sizeof(token))return;
        memcpy(token,chain+start,n);token[n]=0;
        if(!xff_parse_ip(token,addr,&af))return;
        if(!xff_is_trusted(token)) {
            if(!inet_ntop(af,addr,hc->forwarded_ip,sizeof(hc->forwarded_ip)))return;
            hc->forwarded_ip_valid=1;return;
        }
        if(delimiter==0)break;
        end=delimiter-1;
    }
    /* All forwarded hops trusted: use the leftmost (original) hop. */
    if(xff_parse_ip(token,addr,&af) && inet_ntop(af,addr,hc->forwarded_ip,sizeof(hc->forwarded_ip)))hc->forwarded_ip_valid=1;
}
#endif
