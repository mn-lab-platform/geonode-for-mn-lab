(function () {

    function getToken() {
        let cookieval = null;
        if (document.cookie && document.cookie !== '') {
            let cookies = document.cookie.split(';');
            for (let i = 0; i < cookies.length; i++) {
                let cookie = cookies[i].trim();
                if (cookie.substring(0, 10) === 'csrftoken=') {
                    cookieval = decodeURIComponent(cookie.substring(10));
                    break;
                }
            }
        }
        return cookieval || document.querySelector('[name=csrfmiddlewaretoken]')?.value;
    }

    function getSelectExternal() {
        let input = document.getElementById("root_external_keywords") ||
            document.querySelector('input[id*="external_keywords"]');
        return input ? input.closest('.Select-control') : null;
    }

    function getSelectMn() {
        let input = document.getElementById("root_mn_thesaurus_keywords") ||
            document.querySelector('input[id*="mn_thesaurus_keywords"]');
        return input ? input.closest('.Select-control') : null;
    }

    function initExternal() {
        let container = getSelectExternal();
        if (!container)
            return false;
        if (container.querySelector('#external_change_button'))
            return true;

        let btn = document.createElement("button");
        btn.type = "button";
        btn.id = "external_change_button";
        btn.classList.add('btn', 'btn-default')
        btn.style.zIndex = '10';
        btn.innerHTML = 'Change';
        btn.onclick = openDialogExternal;
        container.appendChild(btn);
        return true;
    }

    function initMn() {
        let container = getSelectMn();
        if (!container)
            return false;
        if (container.querySelector('#mn_change_button'))
            return true;

        let btn = document.createElement("button");
        btn.type = "button";
        btn.id = "mn_change_button";
        btn.classList.add('btn', 'btn-default')
        btn.style.zIndex = '10';
        btn.innerHTML = 'Change';
        btn.onclick = openDialogMn;
        container.appendChild(btn);
        return true;
    }

    function openDialogExternal() {
        let updateb = Array.prototype.find.call(document.querySelectorAll('button.btn'), b => b.textContent.includes('Update'));
        if (updateb) {
            updateb.click();
        }

        let overlay = document.createElement('div');
        let dialog = document.createElement('div');
        let closeb = document.createElement('span');
        let title = document.createElement('h2');

        let searchdiv = document.createElement('div');
        let searchin = document.createElement('input');
        let searchb = document.createElement('button');
        let retdiv = document.createElement('div');
        let saveb = document.createElement('button');

        const searchcheckdiv = document.createElement('div');
        searchcheckdiv.classList.add('plugin_searchdiv');
        searchcheckdiv.innerHTML = `
            <input type="checkbox" id="wdcheck" checked> Wikidata
            <input type="checkbox" id="whgcheck" checked> WH Gazetteer
        `;

        saveb.textContent = 'Add selected';
        closeb.innerHTML = 'Close';
        title.textContent = 'Browse Tags';
        searchin.placeholder = 'Enter at least 3 characters or press Enter';
        searchb.textContent = 'Search';

        overlay.classList.add('plugin_overlay');
        dialog.classList.add('plugin_dialog');
        closeb.classList.add('btn', 'btn-default');
        searchdiv.classList.add('plugin_searchdiv');
        searchin.classList.add('plugin_searchin');
        searchb.classList.add('btn', 'btn-default');
        retdiv.classList.add('plugin_retdiv');
        saveb.classList.add('btn', 'btn-default');

        closeb.style.position = 'absolute';
        closeb.style.right = '20px';

        searchdiv.appendChild(searchin);
        searchdiv.appendChild(searchb);
        dialog.appendChild(closeb);
        dialog.appendChild(title);
        dialog.appendChild(searchdiv);
        dialog.appendChild(searchcheckdiv);
        dialog.appendChild(retdiv);
        dialog.appendChild(saveb);
        overlay.appendChild(dialog);
        document.body.appendChild(overlay);
        searchin.focus();

        saveb.addEventListener('click', async () => {
            let sCheckbs = Array.from(retdiv.querySelectorAll('input[type="checkbox"]:checked'));
            if (sCheckbs.length === 0) {
                return;
            }

            let hash = window.location.hash.split('/');
            let resourceId = hash[hash.length - 1];

            if (!resourceId || isNaN(resourceId)) {
                return;
            }

            let sTags = sCheckbs.map(checkbox => {
                let resultItem = checkbox.closest('.plugin_retitem');
                let link = resultItem.querySelector('a');
                return {
                    id: checkbox.value,
                    label: link.textContent.split(' [')[0]
                };
            });

            try {
                let response = await fetch('/api/v2/external/add_tags/', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': getToken()
                    },
                    body: JSON.stringify({
                        resource_id: resourceId,
                        keywords: sTags
                    })
                });

                let result = await response.json();

                if (response.ok && result.status === "success") {
                    overlay.remove();
                    window.location.reload();
                } else {
                    alert('Tags could not be saved.');
                }
            } catch (error) {
                console.error('Error saving tags:', error);
            }
        });

        closeb.addEventListener('click', () => overlay.remove());
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay) overlay.remove();
        });

        let searchTags = async () => {
            let query = searchin.value.trim();
            if (!query) return;

            try {
                let selectedgazetteers = [];
                if (document.getElementById('wdcheck').checked) {
                    selectedgazetteers.push('wd');
                }
                if (document.getElementById('whgcheck').checked) {
                    selectedgazetteers.push('whg');
                }

                retdiv.innerHTML = 'Please wait...';
                let apiUrl = `/api/v2/external/search/?q=${encodeURIComponent(query)}&limit=10&g=${selectedgazetteers.join(',')}`;
                let response = await fetch(apiUrl);
                let data = await response.json();

                retdiv.innerHTML = '';

                if (!data.results || data.results.length === 0) {
                    retdiv.innerHTML = 'No results';
                    return;
                }

                data.results.forEach(item => {
                    let retitem = document.createElement('div');
                    retitem.classList.add('plugin_retitem');

                    let checkbox = document.createElement('input');
                    checkbox.type = 'checkbox';
                    checkbox.value = item.id;
                    checkbox.style.transform = 'scale(1.5)';

                    let iteminfodiv = document.createElement('div');
                    iteminfodiv.style.display = 'flex';
                    iteminfodiv.style.flexDirection = 'column';
                    iteminfodiv.style.marginLeft = '10px';

                    let link = document.createElement('a');
                    if (item.id.startsWith('wd:')) {
                        link.href = `https://www.wikidata.org/wiki/${item.id.split(':')[1]}`;
                    } else if (item.id.startsWith('whg:')) {
                        link.href = `https://whgazetteer.org/places/${item.id.split(':')[1]}/detail`;
                    }

                    let source = item.id.startsWith('wd:') ? 'Wikidata' : 'WH Gazetteer';
                    link.textContent = `${item.label} [${source}]`;
                    link.target = '_blank';
                    link.classList.add('plugin_link');

                    let desc = document.createElement('div');
                    desc.textContent = item.description || 'No description available';
                    desc.style.color = '#888888';
                    desc.style.fontSize = '0.9em';
                    desc.style.marginTop = '2px';
                    desc.style.whiteSpace = 'pre-line';

                    iteminfodiv.appendChild(link);
                    iteminfodiv.appendChild(desc);

                    retitem.appendChild(checkbox);
                    retitem.appendChild(iteminfodiv);
                    retdiv.appendChild(retitem);
                });
            } catch (error) {
                retdiv.innerHTML = 'error';
                console.error(error);
            }
        };

        searchb.addEventListener('click', searchTags);
        searchin.addEventListener('keypress', (e) => {
            let inputinterval = setInterval(function () {
                if (searchin.value.length > 2 || e.key === 'Enter') {
                    clearInterval(inputinterval);
                    searchTags();
                }
            }, 1500);
        });
    }

    function openDialogMn() {
        let updateb = Array.prototype.find.call(document.querySelectorAll('button.btn'), b => b.textContent.includes('Update'));
        if (updateb) {
            updateb.click();
        }

        let overlay = document.createElement('div');
        let dialog = document.createElement('div');
        let closeb = document.createElement('span');
        let title = document.createElement('h2');

        let searchdiv = document.createElement('div');
        let searchin = document.createElement('input');
        let searchb = document.createElement('button');
        let retdiv = document.createElement('div');
        let saveb = document.createElement('button');

        saveb.textContent = 'Add selected';
        closeb.innerHTML = 'Close';
        title.textContent = 'Browse MN Thesaurus';
        searchin.placeholder = 'Enter at least 3 characters or press Enter';
        searchb.textContent = 'Search';

        overlay.classList.add('plugin_overlay');
        dialog.classList.add('plugin_dialog');
        closeb.classList.add('btn', 'btn-default');
        searchdiv.classList.add('plugin_searchdiv');
        searchin.classList.add('plugin_searchin');
        searchb.classList.add('btn', 'btn-default');
        retdiv.classList.add('plugin_retdiv');
        saveb.classList.add('btn', 'btn-default');

        closeb.style.position = 'absolute';
        closeb.style.right = '20px';

        searchdiv.appendChild(searchin);
        searchdiv.appendChild(searchb);
        dialog.appendChild(closeb);
        dialog.appendChild(title);
        dialog.appendChild(searchdiv);
        dialog.appendChild(retdiv);
        dialog.appendChild(saveb);
        overlay.appendChild(dialog);
        document.body.appendChild(overlay);
        searchin.focus();

        saveb.addEventListener('click', async () => {
            let sCheckbs = Array.from(retdiv.querySelectorAll('input[type="checkbox"]:checked'));
            if (sCheckbs.length === 0) {
                return;
            }

            let hash = window.location.hash.split('/');
            let resourceId = hash[hash.length - 1];

            if (!resourceId || isNaN(resourceId)) {
                return;
            }

            let sTags = sCheckbs.map(checkbox => {
                let resultItem = checkbox.closest('.plugin_retitem');
                let link = resultItem.querySelector('a');
                return {
                    id: checkbox.value,
                    label: link.textContent
                };
            });

            try {
                let response = await fetch('/api/v2/mn-thesaurus/add_tags/', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': getToken()
                    },
                    body: JSON.stringify({
                        resource_id: resourceId,
                        keywords: sTags
                    })
                });

                let result = await response.json();

                if (response.ok && result.status === "success") {
                    overlay.remove();
                    window.location.reload();
                } else {
                    alert('Tags could not be saved.');
                }
            } catch (error) {
                console.error('Error saving tags:', error);
            }
        });

        closeb.addEventListener('click', () => overlay.remove());
        overlay.addEventListener('click', (e) => {
            if (e.target === overlay) overlay.remove();
        });

        let searchTags = async () => {
            let query = searchin.value.trim();
            if (!query) return;

            try {
                retdiv.innerHTML = 'Please wait...';
                let apiUrl = `/api/v2/mn-thesaurus/search/?q=${encodeURIComponent(query)}&limit=10`;
                let response = await fetch(apiUrl);
                let data = await response.json();

                retdiv.innerHTML = '';

                if (!data.results || data.results.length === 0) {
                    retdiv.innerHTML = 'No results';
                    return;
                }

                data.results.forEach(item => {
                    let retitem = document.createElement('div');
                    retitem.classList.add('plugin_retitem');

                    let checkbox = document.createElement('input');
                    checkbox.type = 'checkbox';
                    checkbox.value = item.id;
                    checkbox.style.transform = 'scale(1.5)';

                    let iteminfodiv = document.createElement('div');
                    iteminfodiv.style.display = 'flex';
                    iteminfodiv.style.flexDirection = 'column';
                    iteminfodiv.style.marginLeft = '10px';

                    let link = document.createElement('a');
                    link.href = item.id;
                    link.textContent = item.label;
                    link.target = '_blank';
                    link.classList.add('plugin_link');

                    let desc = document.createElement('div');
                    desc.textContent = item.description || 'No description available';
                    desc.style.color = '#888888';
                    desc.style.fontSize = '0.9em';
                    desc.style.marginTop = '2px';
                    desc.style.whiteSpace = 'pre-line';

                    iteminfodiv.appendChild(link);
                    iteminfodiv.appendChild(desc);

                    retitem.appendChild(checkbox);
                    retitem.appendChild(iteminfodiv);
                    retdiv.appendChild(retitem);
                });
            } catch (error) {
                retdiv.innerHTML = 'error';
                console.error(error);
            }
        };

        searchb.addEventListener('click', searchTags);
        searchin.addEventListener('keypress', (e) => {
            let inputinterval = setInterval(function () {
                if (searchin.value.length > 2 || e.key === 'Enter') {
                    clearInterval(inputinterval);
                    searchTags();
                }
            }, 1500);
        });
    }

    function onload() {
        let loadExternal = setInterval(function () {
            if (initExternal()) {
                clearInterval(loadExternal);
            }
        }, 500);

        let loadMn = setInterval(function () {
            if (initMn()) {
                clearInterval(loadMn);
            }
        }, 500);

        setInterval(function () {
            let metadata_external_keywords = document.getElementById("metadata_external_keywords");
            if (metadata_external_keywords !== null) {
                let regexwd = /\[wd:(Q\d+)\](?!\s*<\/a>)/g;
                let regexwhg = /\[whg:(\d+)\](?!\s*<\/a>)/g;

                metadata_external_keywords.innerHTML = metadata_external_keywords.innerHTML
                    .replace(regexwd, '<a href="https://www.wikidata.org/wiki/$1" target="_blank" rel="noopener noreferrer">[$1]</a>')
                    .replace(regexwhg, '<a href="https://whgazetteer.org/places/$1/detail" target="_blank" rel="noopener noreferrer">[$1]</a>');
            }

            let metadata_mn_thesaurus_keywords = document.getElementById("metadata_mn_thesaurus_keywords");
            if (metadata_mn_thesaurus_keywords !== null) {
                let regexmn = /\[(Q\d+)\](?!\s*<\/a>)/g;

                metadata_mn_thesaurus_keywords.innerHTML = metadata_mn_thesaurus_keywords.innerHTML
                    .replace(regexmn, '<a href="https://thesaurus.mn.cenagis.edu.pl/entity/$1" target="_blank" rel="noopener noreferrer">[$1]</a>');
            }
        }, 1000);
    }

    if (document.readyState === "complete" || document.readyState === "interactive") {
        onload();
    } else {
        window.addEventListener("DOMContentLoaded", onload);
    }

})();