# XCstream v0.10.0-beta — Direct integration

Direct works with Kernel or any trusted client that can send HTTP headers and consume MPEG-TS. Enable Direct in Setup. Send GET /direct to the streaming port with one XCstream-Source header containing the HTTP(S) media address. Optional headers: XCstream-Name, XCstream-XMLTV-ID and XCstream-Proxy.

For Direct-only operation, turn off both Standard M3U and HDHomeRun. Configure an XMLTV guide independently if needed. Restrict Direct to trusted callers because they select outbound requests.
