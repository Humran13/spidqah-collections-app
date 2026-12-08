/* Admin contributor matching. The Admin searches existing contributors and
   explicitly picks one. Nothing here guesses, ranks by similarity or creates
   contributors - it only lists what the server returns for a plain text search. */
(function () {
  var modal = document.getElementById('matchModal');
  if (!modal) return;
  var form = document.getElementById('matchForm');
  var search = document.getElementById('matchSearch');
  var results = document.getElementById('matchResults');
  var idField = document.getElementById('matchContributorId');
  var save = document.getElementById('matchSave');
  var sameWrap = document.getElementById('matchSameWrap');
  var sameCount = document.getElementById('matchSameCount');
  var sameBox = document.getElementById('matchSame');
  var timer = null, seq = 0;

  function reset() {
    idField.value = '';
    save.disabled = true;
    save.textContent = 'Match';
    results.innerHTML = '';
  }

  function render(items) {
    results.innerHTML = '';
    if (!items.length) {
      var none = document.createElement('div');
      none.className = 'text-muted small py-2';
      none.textContent = 'No matching contributors.';
      results.appendChild(none);
      return;
    }
    items.forEach(function (c) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'result-btn';
      b.textContent = c.name;
      b.addEventListener('click', function () {
        idField.value = c.id;
        results.querySelectorAll('.result-btn').forEach(function (x) { x.classList.remove('selected'); });
        b.classList.add('selected');
        save.disabled = false;
        save.textContent = 'Match to ' + c.name;
      });
      results.appendChild(b);
    });
  }

  function load() {
    var mine = ++seq;
    var url = search.dataset.searchUrl + '?q=' + encodeURIComponent(search.value.trim());
    fetch(url, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : []; })
      .then(function (items) { if (mine === seq) { idField.value = ''; save.disabled = true; save.textContent = 'Match'; render(items); } });
  }

  modal.addEventListener('show.bs.modal', function (ev) {
    var src = ev.relatedTarget;
    form.setAttribute('action', src.dataset.matchUrl);
    form.querySelector('[name=next]').value = src.dataset.next || '';
    document.getElementById('matchTitle').textContent = src.dataset.bookName;
    var othersUnmatched = parseInt(src.dataset.same || '0', 10); // OTHER unmatched entries with this exact name
    sameBox.checked = false;
    if (othersUnmatched > 0) { sameCount.textContent = othersUnmatched; document.getElementById('matchSameNoun').textContent = othersUnmatched === 1 ? 'other entry' : 'other entries'; sameWrap.classList.remove('d-none'); }
    else { sameWrap.classList.add('d-none'); }
    search.value = '';
    reset();
  });
  modal.addEventListener('shown.bs.modal', function () { search.focus(); load(); });
  search.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(load, 200); });

  var ex = document.getElementById('excludeModal');
  if (ex) {
    ex.addEventListener('show.bs.modal', function (ev) {
      var src = ev.relatedTarget;
      document.getElementById('excludeForm').setAttribute('action', src.dataset.excludeUrl);
      document.querySelector('#excludeForm [name=next]').value = src.dataset.next || '';
      document.getElementById('excludeName').textContent = src.dataset.bookName;
      document.getElementById('excludeReason').value = '';
    });
  }
})();
