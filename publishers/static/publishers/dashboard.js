(() => {
    const search = document.getElementById('archive-search');
    const status = document.getElementById('archive-search-status');
    if (!search || !status) return;
    const cards = [...document.querySelectorAll('[data-game-name]')];
    search.addEventListener('input', () => {
        const query = search.value.trim().toLocaleLowerCase();
        let count = 0;
        cards.forEach(card => {
            card.hidden = !card.dataset.gameName.toLocaleLowerCase().includes(query);
            if (!card.hidden) count += 1;
        });
        status.hidden = !query;
        status.textContent = count ? `${count} matching archives` : 'No archives match your search.';
    });
})();
