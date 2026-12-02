/* SB Admin 2–style sidebar toggle + scroll-to-top (Bootstrap 5) */
(function () {
  "use strict";

  function ready(fn) {
    if (document.readyState !== "loading") fn();
    else document.addEventListener("DOMContentLoaded", fn);
  }

  ready(function () {
    var sidebar = document.getElementById("accordionSidebar");
    var toggle = document.getElementById("sidebarToggle");
    // "toggled" means collapsed on desktop but open (off-canvas) on mobile, so the
    // saved desktop preference must never be applied below the breakpoint.
    var mobileMq = window.matchMedia("(max-width: 767.98px)");
    var backdrop = null;

    function desktopPref() {
      try {
        return localStorage.getItem("cm-sidebar-toggled") === "1";
      } catch (e) {
        return false;
      }
    }

    function setMobileOpen(open) {
      if (!sidebar) return;
      sidebar.classList.toggle("toggled", open);
      document.body.classList.toggle("sidebar-open", open);
      if (toggle) toggle.setAttribute("aria-expanded", open ? "true" : "false");
    }

    function applyLayout() {
      if (!sidebar) return;
      if (mobileMq.matches) {
        setMobileOpen(false);
      } else {
        document.body.classList.remove("sidebar-open");
        sidebar.classList.toggle("toggled", desktopPref());
        if (toggle) toggle.setAttribute("aria-expanded", desktopPref() ? "false" : "true");
      }
    }

    function toggleSidebar() {
      if (!sidebar) return;
      if (mobileMq.matches) {
        setMobileOpen(!sidebar.classList.contains("toggled"));
        return;
      }
      sidebar.classList.toggle("toggled");
      var collapsed = sidebar.classList.contains("toggled");
      if (toggle) toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      try {
        localStorage.setItem("cm-sidebar-toggled", collapsed ? "1" : "0");
      } catch (e) {
        /* ignore */
      }
    }

    if (sidebar) {
      backdrop = document.createElement("div");
      backdrop.className = "sidebar-backdrop";
      backdrop.setAttribute("aria-hidden", "true");
      backdrop.addEventListener("click", function () {
        setMobileOpen(false);
      });
      document.body.appendChild(backdrop);

      sidebar.addEventListener("click", function (e) {
        if (mobileMq.matches && e.target.closest("a.nav-link")) setMobileOpen(false);
      });
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && document.body.classList.contains("sidebar-open")) {
          setMobileOpen(false);
        }
      });
      if (mobileMq.addEventListener) mobileMq.addEventListener("change", applyLayout);
      else if (mobileMq.addListener) mobileMq.addListener(applyLayout);
      applyLayout();
    }

    if (toggle) toggle.addEventListener("click", toggleSidebar);

    var tokenInput = document.getElementById("token");
    var tokenToggle = document.getElementById("token-visibility");
    if (tokenInput && tokenToggle) {
      tokenToggle.addEventListener("click", function () {
        var show = tokenInput.type === "password";
        tokenInput.type = show ? "text" : "password";
        tokenToggle.setAttribute("aria-pressed", show ? "true" : "false");
        tokenToggle.setAttribute(
          "aria-label",
          show ? "Hide token" : "Show token"
        );
        tokenToggle.title = show ? "Hide token" : "Show token";
        var icon = tokenToggle.querySelector("i");
        if (icon) {
          icon.classList.toggle("fa-eye", !show);
          icon.classList.toggle("fa-eye-slash", show);
        }
      });
    }

    var scrollBtn = document.querySelector(".scroll-to-top");
    if (scrollBtn) {
      window.addEventListener("scroll", function () {
        if (window.scrollY > 100) scrollBtn.classList.add("show");
        else scrollBtn.classList.remove("show");
      });
      scrollBtn.addEventListener("click", function (e) {
        e.preventDefault();
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
    }
  });
})();
