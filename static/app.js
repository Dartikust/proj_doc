
const zone = document.getElementById('uploadForm');
const input = document.getElementById('fileInput');
const choose = document.getElementById('chooseFileBtn');
const selected = document.getElementById('selectedFile');
const upload = document.getElementById('uploadBtn');
const uploadSpinner = document.getElementById('uploadSpinner');
const uploadBtnText = document.getElementById('uploadBtnText');
const uploadLoading = document.getElementById('uploadLoading');
const uploadLoadingText = document.getElementById('uploadLoadingText');
if (zone && input && choose && selected && upload) {
    const updateFile = () => {
        const file = input.files && input.files[0];

        if (!file) {
            selected.textContent = '';
            upload.classList.remove('visible');
            return;
        }

        const size = file.size < 1024 * 1024
            ? `${Math.max(1, Math.round(file.size / 1024))} КБ`
            : `${(file.size / 1024 / 1024).toFixed(1)} МБ`;

        selected.replaceChildren();

        const name = document.createElement('strong');
        name.textContent = file.name;

        const fileSize = document.createElement('span');
        fileSize.textContent = size;

        selected.append(name, fileSize);
        upload.classList.add('visible');
    };

    choose.addEventListener('click', () => input.click());
    input.addEventListener('change', updateFile);

    ['dragenter', 'dragover'].forEach(eventName => {
        zone.addEventListener(eventName, event => {
            event.preventDefault();
            zone.classList.add('dragover');
        });
    });

    ['dragleave', 'drop'].forEach(eventName => {
        zone.addEventListener(eventName, event => {
            event.preventDefault();
            zone.classList.remove('dragover');
        });
    });

    zone.addEventListener('drop', event => {
        if (!event.dataTransfer.files.length) return;

        const transfer = new DataTransfer();
        transfer.items.add(event.dataTransfer.files[0]);
        input.files = transfer.files;
        updateFile();
    });
}

if (zone && upload && uploadLoading) {
    zone.addEventListener('submit', event => {
        if (!input.files || !input.files.length) {
            event.preventDefault();
            return;
        }

        // Сначала собираем данные формы, пока input ещё включён.
        const formData = new FormData(zone);

        // Отправляем запрос самостоятельно, сохраняя поле file.
        event.preventDefault();

        upload.disabled = true;
        choose.disabled = true;
        input.disabled = true;
        zone.setAttribute('aria-busy', 'true');

        upload.classList.add('is-loading');
        uploadLoading.hidden = false;

        if (uploadSpinner) uploadSpinner.hidden = false;
        if (uploadBtnText) uploadBtnText.textContent = 'Обрабатываем…';

        if (uploadLoadingText) {
            uploadLoadingText.textContent = 'Отправляем документ на обработку…';
        }

        const recognitionTimer = setTimeout(() => {
            if (uploadLoadingText) {
                uploadLoadingText.textContent =
                    'Распознаём реквизиты с помощью ИИ…';
            }
        }, 3000);

        const waitingTimer = setTimeout(() => {
            if (uploadLoadingText) {
                uploadLoadingText.textContent =
                    'Ожидаем ответ нейросети. Документ ещё обрабатывается…';
            }
        }, 15000);

        fetch(zone.action, {
            method: 'POST',
            body: formData
        })
        .then(response => {
            if (response.redirected) {
                window.location.href = response.url;
                return;
            }

            if (!response.ok) {
                throw new Error(`Ошибка сервера: ${response.status}`);
            }

            window.location.href = '/';
        })
        .catch(error => {
            uploadLoadingText.textContent = error.message;
            upload.disabled = false;
            choose.disabled = false;
            input.disabled = false;
            if (uploadSpinner) uploadSpinner.hidden = true;
            if (uploadBtnText) {
                uploadBtnText.textContent = 'Попробовать ещё раз';
            }
            upload.classList.remove('is-loading');
        })
        .finally(() => {
            clearTimeout(recognitionTimer);
            clearTimeout(waitingTimer);
            zone.setAttribute('aria-busy', 'false');
        });
    });
}

for (const row of document.querySelectorAll('.clickable-row')) {
    const open = () => {
        const href = row.dataset.href;
        if (href) window.location.href = href;
    };

    row.addEventListener('click', event => {
        if (event.target.closest('a, button, input, select')) return;
        open();
    });

    row.addEventListener('keydown', event => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            open();
        }
    });
}

