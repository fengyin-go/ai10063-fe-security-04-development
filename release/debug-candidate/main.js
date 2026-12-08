// 内部调试资料 / internal debug build —— 严禁随公开静态资源发布
// @release-version: DEBUG-ONLY
// # sourceMappingURL=main.js.map
const __DEBUG__ = true;
const DEBUG_SOURCE_MARKER_S11 = "DEBUG_SECRET_BODY_TOKEN_s11fixture-plain";
function debugProbe() {
  debugger;
  console.debug("internal debug payload s11fixture-plain");
  return __DEBUG__;
}
export { debugProbe };
