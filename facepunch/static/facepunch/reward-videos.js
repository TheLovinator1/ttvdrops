// The poster remains usable without JavaScript and while a video is loading.
(() => {
    const visible = new Set();

    function update(video) {
        if (!visible.has(video) || document.hidden || navigator.connection?.saveData) {
            video.pause();
            return;
        }
        // Inline previews wait for visibility before making an MP4 request.
        // The archive supplies a source element directly.
        if (!video.hasAttribute("src") && video.dataset.rewardVideo) {
            video.src = video.dataset.rewardVideo;
            video.load();
        }
        video.muted = true;
        video.play().catch(() => {
            // Browsers can decline autoplay. Keep the poster.
        });
    }

    const observer = new IntersectionObserver(entries => {
        for (const { target, isIntersecting } of entries) {
            if (isIntersecting) visible.add(target);
            else visible.delete(target);
            update(target);
        }
    });

    function observeRewardVideos(root) {
        root.querySelectorAll("video[data-reward-video]").forEach(video => {
            observer.observe(video);
        });
    }

    document.addEventListener("error", event => {
        const video = event.target;
        if (!(video instanceof HTMLVideoElement) || !video.dataset.rewardVideo) return;
        observer.unobserve(video);
        visible.delete(video);
        video.replaceWith(...video.childNodes);
    }, true);

    document.addEventListener("visibilitychange", () => visible.forEach(update));
    window.addEventListener("ttvdrops:panelchange", () => observeRewardVideos(document));
    window.observeRewardVideos = observeRewardVideos;
    observeRewardVideos(document);
})();
