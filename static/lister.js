// Photo gallery (item page + draft editor) and the draft editor's category search.
(() => {
  if (window.__ebayLister) return;
  window.__ebayLister = true;
  const el = (tag, props = {}, ...kids) => {
    const n = Object.assign(document.createElement(tag), props);
    n.append(...kids);
    return n;
  };

  // Phone photos are bigger than eBay shows. Scale to 2400 px and re-save as JPEG, which also applies the
  // rotation and drops the GPS position. Anything the browser can't decode is sent as it is.
  async function shrink(file) {
    if (file.type === 'image/gif') return file;
    try {
      const bmp = await createImageBitmap(file, { imageOrientation: 'from-image' });
      const k = Math.min(1, 2400 / Math.max(bmp.width, bmp.height));
      const c = el('canvas', { width: Math.round(bmp.width * k), height: Math.round(bmp.height * k) });
      const g = c.getContext('2d');
      g.fillStyle = '#fff';
      g.fillRect(0, 0, c.width, c.height);
      g.drawImage(bmp, 0, 0, c.width, c.height);
      const blob = await new Promise(r => c.toBlob(r, 'image/jpeg', 0.9));
      return blob ? new File([blob], file.name.replace(/\.\w+$/, '') + '.jpg', { type: 'image/jpeg' }) : file;
    } catch { return file; }
  }

  function gallery(box) {
    let photos = JSON.parse(box.dataset.photos), busy = false, dragged = null;
    const max = +box.dataset.max;
    const tiles = el('div', { className: 'elg-tiles' });
    const msg = el('div', { className: 'elg-msg' });
    msg.setAttribute('aria-live', 'polite');
    box.append(tiles, msg);
    const say = (t, err) => { msg.textContent = t || ''; msg.classList.toggle('err', !!err); };

    async function send(fields) {
      const f = new FormData();
      f.append('_csrf', box.dataset.csrf);
      for (const [k, v] of Object.entries(fields)) f.append(k, v);
      let r, j = {};
      try { r = await fetch(box.dataset.url, { method: 'POST', body: f }); } catch { throw new Error('Couldn’t reach FlipDesk.'); }
      try { j = await r.json(); } catch { /* not JSON */ }
      if (!r.ok || !j.photos) throw new Error(j.error || j.detail || `Upload failed (${r.status}).`);
      photos = j.photos;
    }
    async function run(fn) {
      if (busy) return;
      busy = true;
      try { await fn(); say(''); } catch (e) { say(e.message, true); }
      busy = false;
      draw();
    }
    const add = files => run(async () => {
      const list = [...files], errors = [];
      for (let i = 0; i < list.length; i++) {
        say(`Uploading ${i + 1} of ${list.length}…`);
        try { await send({ do: 'add', photo: await shrink(list[i]) }); draw(); } catch (e) { errors.push(e.message); }
      }
      if (errors.length) throw new Error([...new Set(errors)].join(' '));
    });
    const move = (from, to) => run(() => {
      const ids = photos.map(p => p.id);
      ids.splice(to, 0, ids.splice(from, 1)[0]);
      return send({ do: 'order', id: ids.join(',') });
    });

    function draw() {
      tiles.replaceChildren(...photos.map((p, i) => {
        const b = (label, text, off, fn) => {
          const n = el('button', { type: 'button', textContent: text, disabled: off, onclick: fn });
          n.setAttribute('aria-label', `${label} photo ${i + 1}`);
          n.title = label;
          return n;
        };
        const img = el('img', { src: p.url, alt: `Photo ${i + 1}`, loading: 'lazy' });
        const link = el('a', { href: p.url, target: '_blank', rel: 'noopener' }, img);
        const t = el('div', { className: 'elg-tile', draggable: true }, link,
          el('div', { className: 'elg-bar' },
            b('Move left', '‹', i === 0, () => move(i, i - 1)),
            b('Delete', '✕', false, () => confirm('Delete this photo?') && run(() => send({ do: 'delete', id: p.id }))),
            b('Move right', '›', i === photos.length - 1, () => move(i, i + 1))));
        if (i === 0) t.append(el('span', { className: 'main', textContent: 'Main' }));
        t.ondragstart = e => { dragged = i; t.classList.add('drag'); e.dataTransfer.effectAllowed = 'move'; };
        t.ondragend = () => { dragged = null; t.classList.remove('drag'); };
        t.ondragover = e => { if (dragged !== null) e.preventDefault(); };
        t.ondrop = e => { if (dragged !== null && dragged !== i) { e.preventDefault(); e.stopPropagation(); move(dragged, i); } };
        return t;
      }));
      if (photos.length < max) {
        const input = el('input', { type: 'file', accept: 'image/*', multiple: true });
        input.onchange = () => add(input.files);
        tiles.append(el('label', { className: 'elg-add' }, input, el('span', { textContent: '+ Add photos' }),
          el('span', { className: 'small muted', textContent: `${photos.length} of ${max}` })));
      }
    }
    box.ondragover = e => { if (dragged === null) { e.preventDefault(); box.classList.add('over'); } };
    box.ondragleave = () => box.classList.remove('over');
    box.ondrop = e => {
      box.classList.remove('over');
      if (dragged === null && e.dataTransfer.files.length) { e.preventDefault(); add(e.dataTransfer.files); }
    };
    draw();
  }

  function editor(form) {
    const $ = s => form.querySelector(s);
    let dirty = false;
    const press = what => { form.append(el('input', { type: 'hidden', name: 'do', value: what })); dirty = false; form.submit(); };

    // title counter
    const title = $('[name=title]'), count = $('#el-count');
    const tick = () => { count.textContent = `${title.value.trim().length}/80`; count.classList.toggle('neg', title.value.trim().length > 80); };
    title.addEventListener('input', tick);
    tick();

    // category search
    const q = $('#el-q'), list = $('#el-cats');
    async function search() {
      const term = (q.value || title.value).trim();
      if (!term) return;
      list.textContent = 'Searching eBay…';
      try {
        const r = await fetch(form.dataset.categories + '?q=' + encodeURIComponent(term));
        const j = await r.json();
        if (!r.ok) throw new Error(j.error || 'eBay didn’t answer.');
        list.replaceChildren(...j.categories.map(c => el('button', {
          type: 'button', className: 'btn', textContent: c.name,
          onclick: () => { $('[name=category_id]').value = $('[name=category_for]').value = c.id; $('[name=category_name]').value = c.name; press('save'); }
        })));
        if (!j.categories.length) list.textContent = 'No match. Try fewer or more general words.';
      } catch (e) { list.textContent = e.message; }
    }
    $('#el-find').onclick = search;
    q.onkeydown = e => { if (e.key === 'Enter') { e.preventDefault(); search(); } };

    // details that belong to one condition; Best Offer limits
    const cond = $('[name=condition_id]'), offer = $('[name=best_offer]');
    const show = () => {
      form.querySelectorAll('[data-cond]').forEach(n => { n.hidden = !cond || n.dataset.cond !== cond.value; });
      form.querySelectorAll('[data-offer]').forEach(n => { n.hidden = !offer.checked; });
    };
    if (cond) cond.onchange = show;
    offer.onchange = show;
    show();

    form.addEventListener('input', e => { if (!e.target.closest('.elg') && e.target !== q) dirty = true; });
    form.addEventListener('submit', e => {
      const b = e.submitter;
      if (b && b.dataset.ask && !confirm(b.dataset.ask)) { e.preventDefault(); return; }
      dirty = false;
      if (b && b.dataset.busy) setTimeout(() => {      // after the browser has collected the form
        form.querySelectorAll('.el-actions button').forEach(x => { x.disabled = true; });
        b.textContent = b.dataset.busy;
      });
    });
    window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
    window.addEventListener('beforeunload', e => { if (dirty) e.preventDefault(); });
  }

  document.querySelectorAll('.elg').forEach(gallery);
  const form = document.getElementById('el-form');
  if (form) editor(form);
})();
