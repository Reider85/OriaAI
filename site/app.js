(function () {
  "use strict";

  const REPO = "Reider85/OriaAI";
  const CACHE_KEY = "oriaai:repo-stats";
  const CACHE_TTL_MS = 10 * 60 * 1000;

  const header = document.querySelector(".site-header");
  const navToggle = document.querySelector(".nav-toggle");
  const nav = document.getElementById("nav-menu");

  function onScroll() {
    if (header) {
      header.classList.toggle("is-scrolled", window.scrollY > 8);
    }
  }

  window.addEventListener("scroll", onScroll, { passive: true });
  onScroll();

  if (navToggle && nav) {
    navToggle.addEventListener("click", function () {
      const open = navToggle.getAttribute("aria-expanded") === "true";
      navToggle.setAttribute("aria-expanded", String(!open));
      nav.classList.toggle("is-open", !open);
    });

    nav.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        navToggle.setAttribute("aria-expanded", "false");
        nav.classList.remove("is-open");
      });
    });
  }

  const year = document.getElementById("year");
  if (year) {
    year.textContent = String(new Date().getFullYear());
  }

  const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  document.querySelectorAll("video.demo-video").forEach(function (video) {
    if (reduceMotion) {
      video.removeAttribute("autoplay");
      video.pause();
    } else {
      const playPromise = video.play();
      if (playPromise && typeof playPromise.catch === "function") {
        playPromise.catch(function () {});
      }
    }
  });

  const tabs = Array.from(document.querySelectorAll(".tab"));
  function activateTab(tab) {
    tabs.forEach(function (item) {
      const isActive = item === tab;
      item.classList.toggle("is-active", isActive);
      item.setAttribute("aria-selected", String(isActive));
      const panel = document.getElementById(item.getAttribute("aria-controls"));
      if (panel) {
        panel.hidden = !isActive;
      }
    });
  }

  tabs.forEach(function (tab, index) {
    tab.addEventListener("click", function () {
      activateTab(tab);
    });
    tab.addEventListener("keydown", function (event) {
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") {
        return;
      }
      event.preventDefault();
      const direction = event.key === "ArrowRight" ? 1 : -1;
      const next = tabs[(index + direction + tabs.length) % tabs.length];
      next.focus();
      activateTab(next);
    });
  });

  document.querySelectorAll(".copy-btn").forEach(function (button) {
    button.addEventListener("click", async function () {
      const target = document.getElementById(button.getAttribute("data-copy-target"));
      if (!target) {
        return;
      }
      const text = target.textContent.trim();
      let copied = false;
      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(text);
          copied = true;
        }
      } catch (error) {
        copied = false;
      }

      if (!copied) {
        const area = document.createElement("textarea");
        area.value = text;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        try {
          copied = document.execCommand("copy");
        } catch (error) {
          copied = false;
        }
        document.body.removeChild(area);
      }

      button.textContent = copied ? "Copied" : "Copy failed";
      button.classList.toggle("is-copied", copied);
      window.setTimeout(function () {
        button.textContent = "Copy";
        button.classList.remove("is-copied");
      }, 2000);
    });
  });

  function formatCount(value) {
    if (typeof value !== "number" || Number.isNaN(value)) {
      return "—";
    }
    if (value >= 1000) {
      return (value / 1000).toFixed(value >= 10000 ? 0 : 1).replace(/\.0$/, "") + "k";
    }
    return String(value);
  }

  function renderStats(data) {
    if (!data) {
      return;
    }
    document.querySelectorAll("[data-star-count]").forEach(function (node) {
      node.textContent = formatCount(data.stargazers_count);
    });
    document.querySelectorAll("[data-fork-count]").forEach(function (node) {
      node.textContent = formatCount(data.forks_count);
    });
  }

  function readCache() {
    try {
      const raw = window.localStorage.getItem(CACHE_KEY);
      if (!raw) {
        return null;
      }
      const parsed = JSON.parse(raw);
      if (!parsed || !parsed.data || typeof parsed.data.stargazers_count !== "number") {
        return null;
      }
      return parsed;
    } catch (error) {
      return null;
    }
  }

  function writeCache(data) {
    try {
      window.localStorage.setItem(CACHE_KEY, JSON.stringify({ data: data, cachedAt: Date.now() }));
    } catch (error) {
      /* storage is optional */
    }
  }

  async function loadRepoStats() {
    const cached = readCache();
    if (cached) {
      renderStats(cached.data);
      if (Date.now() - cached.cachedAt < CACHE_TTL_MS) {
        return;
      }
    }

    try {
      const response = await fetch("https://api.github.com/repos/" + REPO, {
        headers: { Accept: "application/vnd.github+json" },
        cache: "no-store",
      });
      if (!response.ok) {
        return;
      }
      const data = await response.json();
      if (typeof data.stargazers_count !== "number") {
        return;
      }
      renderStats(data);
      writeCache({ stargazers_count: data.stargazers_count, forks_count: data.forks_count });
    } catch (error) {
      /* rate limit or offline: keep cached value */
    }
  }

  loadRepoStats();
})();
