(() => {
    const preview = document.getElementById('documentText');
    const groups = [...document.querySelectorAll('[data-source-field]')];
    if (!groups.length) return;

    const marks = [...document.querySelectorAll('.source-highlight')];
    const dirty = new Set();
    let activeKey = null;

    function renderMarks() {
        for (const mark of marks) {
            const keys = mark.dataset.sourceFields.split(' ').filter(key => !dirty.has(key));
            mark.dataset.color = keys.includes(activeKey) ? activeKey : (keys[0] || '');
            mark.classList.toggle('is-active', keys.includes(activeKey));
        }
        for (const group of groups) {
            group.classList.toggle('is-source-active', group.dataset.sourceField === activeKey);
        }
    }

    for (const group of groups) {
        const input = group.querySelector('input');
        const key = group.dataset.sourceField;
        const initial = input.value;
        const location = group.querySelector('[data-source-location]');
        const unsaved = group.querySelector('.source-unsaved');
        const link = group.querySelector('.source-jump');
        let current = -1;

        function updateSource() {
            const changed = input.value !== initial;
            if (changed) dirty.add(key); else dirty.delete(key);
            group.classList.toggle('is-source-dirty', changed);
            location.hidden = changed;
            unsaved.hidden = !changed;
            if (changed && activeKey === key) activeKey = null;
            renderMarks();
        }
        input.addEventListener('input', updateSource);
        input.addEventListener('change', updateSource);

        input.addEventListener('focus', () => {
            activeKey = dirty.has(key) ? null : key;
            renderMarks();
        });

        if (!link || !preview) continue;
        const matches = JSON.parse(link.dataset.sourceMatches);
        link.addEventListener('click', event => {
            event.preventDefault();
            if (dirty.has(key)) return;
            current = (current + 1) % matches.length;
            const match = matches[current];
            const target = document.getElementById(match.target);
            if (!target) return;
            activeKey = key;
            renderMarks();
            group.querySelector('[data-source-line]').textContent = `Строка ${match.line}` +
                (matches.length > 1 ? ` · ${current + 1} из ${matches.length}` : '');
            // Повторное нажатие показывает следующее совпадение того же реквизита.
            target.focus({preventScroll: true});
            target.scrollIntoView({block: 'center', inline: 'nearest',
                behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'});
        });
    }

    for (const mark of marks) {
        mark.addEventListener('click', () => {
            const key = mark.dataset.color;
            if (!key) return;
            const group = groups.find(item => item.dataset.sourceField === key);
            activeKey = key;
            renderMarks();
            const input = group?.querySelector('input');
            if (input && !input.disabled && !input.closest('fieldset[disabled]')) {
                input.focus({preventScroll: true});
            }
        });
    }
})();
