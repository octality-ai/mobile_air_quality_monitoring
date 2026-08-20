# Getting AT+HTTPACTION to actually work over HTTPS

Notes from getting the SIM7600G-H's built-in `AT+HTTP*` client to complete a
real HTTPS POST to a Caddy-fronted server. None of this is needed for plain
`http://` URLs - only kicks in once the URL is `https://`.

Module: SIMCOM_SIM7600G-H, firmware `SIM7600G_V2.0.2` (check yours with
`ATI`). **The exact `AT+CSSLCFG` parameter names are firmware-version
dependent** - don't trust a PDF or forum post's parameter names blindly;
confirm what your specific module actually supports first:

```
AT+CSSLCFG=?
```

On this module that printed:
```
+CSSLCFG: "sslversion",(0-9),(0-4)
+CSSLCFG: "authmode",(0-9),(0-3)
+CSSLCFG: "ignorelocaltime",(0-9),(0,1)
+CSSLCFG: "negotiatetime",(0-9),(10-300)
+CSSLCFG: "cacert",(0-9),(5-128)
+CSSLCFG: "clientcert",(0-9),(5-128)
+CSSLCFG: "clientkey",(0-9),(5-128)
+CSSLCFG: "enableSNI",(0-9),(0,1)
+CSSLCFG: "keypwd",(0-9),(0-128)
+CSSLCFG: "ciphersuites",(0-9),(0x002F,0xFFFF)
```

Notably **not** `ignorertctime` or a string `sni` param - both of which are
what SIMCom's official SSL AT Command Manual and several community
posts/gists describe for other firmware revisions. Sending those exact names
here just returns `ERROR` silently (doesn't wedge anything, just does
nothing) - the request then goes out with an unconfigured SSL context and
fails with `+HTTPACTION: <method>,715,0`.

## What `715` means (and the other codes)

`+HTTPACTION: <method>,<statuscode>,<datalen>` - status codes below 200
aren't real HTTP responses, they're modem-internal failure codes (SIMCom
HTTP AT Command Manual, chapter 5):

| Code | Meaning |
|---|---|
| 701 | Alert state |
| 702 | Unknown error |
| 703 | Busy |
| 704 | Connection closed error |
| 705 | Timeout |
| 706 | Receive/send socket data failed |
| 707 | File not exists or other memory error |
| 708 | Invalid parameter |
| 709 | Network error |
| 710 | Start a new SSL session failed |
| 711 | Wrong state |
| 712 | Failed to create socket |
| 713 | Get DNS failed |
| 714 | Connect socket failed |
| **715** | **Handshake failed** |
| 716 | Close socket failed |
| 717 | No network error |
| 718 | Send data timeout |
| 719 | CA missed |
| 600-604 | Not HTTP PDU / Network Error / No memory / DNS Error / Stack Busy |

715 specifically means the TLS handshake itself failed - consistent with a
missing/wrong SNI causing an SNI-routed server (Caddy, nginx with multiple
vhosts, etc.) to refuse the connection outright, since it can't tell the
client which certificate to present.

## The working command sequence

```
AT+HTTPTERM                              // clear any stale session, ignore ERROR here
AT+CGDCONT=1,"IP","<your-apn>"
AT+CSSLCFG="sslversion",0,3              // ctx 0 = the classic HTTP client's default context. 3 = TLS 1.2
AT+CSSLCFG="ignorelocaltime",0,1         // modem's own RTC (not the Pi's) is often unset/wrong;
                                          // this stops it rejecting a valid cert as "not yet valid"
AT+CSSLCFG="enableSNI",0,1               // SNI value is derived from the URL's hostname automatically
AT+HTTPINIT
AT+HTTPPARA="CID",1
AT+HTTPPARA="SSLCFG",0                   // numeric, UNQUOTED - AT+HTTPPARA="SSLCFG","0" (quoted) errors
AT+HTTPPARA="CONNECTTO",60               // see "the wedge" below for why this matters
AT+HTTPPARA="URL","https://your-host/upload"
AT+HTTPPARA="CONTENT","application/json"
AT+HTTPDATA=<len>,10000
  ... wait for "DOWNLOAD", write body, wait for "OK" ...
AT+HTTPACTION=1                          // 1 = POST
  ... wait for "+HTTPACTION:" - see timing note below ...
AT+HTTPREAD=0,1024
AT+HTTPTERM
```

Confirmed working end-to-end against a Caddy server with a real Let's
Encrypt cert (`+HTTPACTION: 1,200,<len>`, body `{"status":"received"}` read
back via `AT+HTTPREAD`).

## The wedge: don't race ahead of `AT+HTTPPARA="CONNECTTO"`

`CONNECTTO` (docs: range 20-120s, **default 120s**) bounds how long the
modem itself will keep trying to connect. The first time we tried this, the
client-side wait for `+HTTPACTION:` gave up after 20s (well under the
modem's own 120s default) and the script moved on to `AT+HTTPREAD` /
`AT+HTTPTERM` while the modem was still internally mid-connection-attempt.

Result: the modem's AT command interpreter stopped answering *anything* -
every subsequent command, including plain `AT`, just got echoed back with no
`OK`/`ERROR`, ever (confirmed by passively listening on the port for 90s
with nothing sent - truly silent, not just slow). It stayed that way until
the module was **physically power-cycled**; no AT command sent over the same
session could recover it, including `AT+CFUN=1,1`/`AT+CRESET` attempts. If
you don't have physical access, and CTRL commands don't work, check whether
your specific HAT has a `PWRKEY` GPIO you can pulse.

The fix: set `CONNECTTO` explicitly to a **known, bounded** value (60s
here), and make sure the client-side wait for `+HTTPACTION:` is always
comfortably *longer* than that (75s here) - never shorter. If a real
`+HTTPACTION:` response still doesn't arrive even after outwaiting
`CONNECTTO`, don't send anything else either; treat it as a failure and
leave the session alone rather than risk the same wedge again.

## Other things that turned out not to matter here

- `AT+HTTPPARA="SSLCFG","1"` on a non-default context (1) instead of 0:
  errors on this firmware. Context 0 (the default) is what actually needs
  configuring for the classic `AT+HTTP*` client - don't create/use a
  separate context unless you have a specific reason to.
- Buying a domain: not required. `sslip.io` (see `server/VPS_SETUP.md`)
  gives Caddy a real, publicly-resolvable hostname for a bare IP, which is
  all `enableSNI` needs on the client side and all Caddy needs on the server
  side to pick the right cert.
