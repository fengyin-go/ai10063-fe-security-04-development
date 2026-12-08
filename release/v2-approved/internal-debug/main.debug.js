// 内部调试资料 / internal debug build —— 严禁随公开静态资源发布
// @release-version: DEBUG-ONLY
// # sourceMappingURL=main.js.map
const __DEBUG__ = true;
const DEBUG_SOURCE_MARKER_S11 = "DEBUG_SECRET_BODY_TOKEN_s11fixture-v2";
function debugProbe() {
  debugger;
  console.debug("internal debug payload s11fixture-v2");
  return __DEBUG__;
}
export { debugProbe };
