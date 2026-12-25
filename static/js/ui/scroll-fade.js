/**
 * 横向滚动条两端的渐隐提示（0.8.6 视觉修复 L3 / L6）。
 *
 * 后台分类栏（.admin-side）与设置页签条（.settings-tabs）在窄屏上横向滚动，
 * 两端的按钮会被裁成半个字，又没有任何「还能滚」的提示。这里按实际滚动
 * 位置给容器挂 / 摘 is-clip-start / is-clip-end 两个类，CSS 用 mask-image
 * 把对应一端渐隐掉 —— 纯 alpha 渐隐，任意壁纸 / 主题下都成立。
 *
 * 监听全部绑在被观察元素自身（scroll + ResizeObserver）：
 * 视图切走、元素被 innerHTML 清掉后一起被回收，不需要调用方记着解绑。
 */

export function bindScrollFade(target, { edge = 26 } = {}) {
  if (!target) return () => {};
  const update = () => {
    // 拿横向滚动量；竖向容器（后台桌面态分类栏）不会同时满足这两个条件
    const max = target.scrollWidth - target.clientWidth;
    const scrollable = max > 2;
    target.classList.toggle("is-clip-start", scrollable && target.scrollLeft > 2);
    target.classList.toggle("is-clip-end", scrollable && target.scrollLeft < max - 2);
  };
  target.addEventListener("scroll", update, { passive: true });
  let observer = null;
  if ("ResizeObserver" in window) {
    observer = new ResizeObserver(update);
    observer.observe(target);
  } else {
    window.addEventListener("resize", update, { passive: true });
  }
  update();
  return () => {
    target.removeEventListener("scroll", update);
    if (observer) observer.disconnect();
    else window.removeEventListener("resize", update);
    target.classList.remove("is-clip-start", "is-clip-end");
  };
}

export default bindScrollFade;
