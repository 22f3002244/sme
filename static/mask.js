(() => {
  document.querySelectorAll('[data-city-select]').forEach(select => {
    const otherField = select.form.querySelector('[data-city-other]');
    const otherInput = otherField.querySelector('input');
    const updateOtherCity = () => {
      const isOther = select.value === '__other__';
      otherField.hidden = !isOther;
      otherInput.required = isOther;
      if (!isOther) otherInput.value = '';
    };
    select.addEventListener('change', updateOtherCity);
    updateOtherCity();
  });

  document.querySelectorAll('input[type=file]').forEach(input => {
    input.addEventListener('change', async () => {
      input.setCustomValidity('');
      const file = input.files[0];
      if (!file) return;
      const maxMb = Number(input.dataset.maxMb);
      if (maxMb && file.size > maxMb * 1024 * 1024) {
        input.value = '';
        alert(`Choose a file no larger than ${maxMb} MB.`);
        return;
      }
      if (!input.hasAttribute('data-mask') || !file.type.startsWith('image/')) return;
      try {
        await openEditor(input, file);
      } catch {
        input.value = '';
        alert('This photo could not be opened. Try a JPG or PNG.');
      }
    });
  });

  async function openEditor(input, file) {
    input.setCustomValidity('Finish masking the photo first.');
    const image = await createImageBitmap(file);
    const scale = Math.min(1, 2000 / Math.max(image.width, image.height));
    const dialog = document.createElement('dialog');
    dialog.className = 'mask';
    dialog.innerHTML = `
      <p>Drag over QR codes, barcodes, booking IDs and personal details.</p>
      <canvas></canvas>
      <p class="hint" role="status"></p>
      <div class="row">
        <button type="button" class="ghost" data-do="find">Find QR codes</button>
        <button type="button" class="ghost" data-do="undo">Undo</button>
        <button type="button" class="ghost" data-do="cancel">Cancel</button>
        <button type="button" data-do="save">Use this photo</button>
      </div>`;
    document.body.append(dialog);

    const canvas = dialog.querySelector('canvas');
    const status = dialog.querySelector('[role=status]');
    const ctx = canvas.getContext('2d');
    canvas.width = Math.round(image.width * scale);
    canvas.height = Math.round(image.height * scale);
    const boxes = [];
    let start = null, draft = null, saved = false;

    const draw = () => {
      ctx.drawImage(image, 0, 0, canvas.width, canvas.height);
      ctx.fillStyle = '#000';
      [...boxes, draft].filter(Boolean).forEach(b => ctx.fillRect(...b));
    };
    const point = e => {
      const r = canvas.getBoundingClientRect();
      return [(e.clientX - r.left) * canvas.width / r.width,
              (e.clientY - r.top) * canvas.height / r.height];
    };
    const rect = (a, b) => [Math.min(a[0], b[0]), Math.min(a[1], b[1]),
                            Math.abs(a[0] - b[0]), Math.abs(a[1] - b[1])];

    canvas.onpointerdown = e => { start = point(e); canvas.setPointerCapture(e.pointerId); };
    canvas.onpointermove = e => { if (start) { draft = rect(start, point(e)); draw(); } };
    canvas.onpointerup = () => {
      if (draft && draft[2] > 4 && draft[3] > 4) boxes.push(draft);
      start = draft = null; draw();
    };
    canvas.onpointercancel = () => { start = draft = null; draw(); };

    const find = dialog.querySelector('[data-do=find]');
    find.hidden = !('BarcodeDetector' in window);
    find.onclick = async () => {
      try {
        const codes = await new BarcodeDetector().detect(image);
        codes.forEach(({ boundingBox: b }) => boxes.push(
          [b.x * scale - 8, b.y * scale - 8, b.width * scale + 16, b.height * scale + 16]));
        draw();
        status.textContent = codes.length ? 'Masked what was found. Please check the photo.'
          : 'No codes found. Mask them by hand if you see any.';
      } catch { status.textContent = 'Auto-detect failed. Mask by hand.'; }
    };
    dialog.querySelector('[data-do=undo]').onclick = () => { boxes.pop(); draw(); };
    dialog.querySelector('[data-do=cancel]').onclick = () => dialog.close();
    dialog.querySelector('[data-do=save]').onclick = () => canvas.toBlob(blob => {
      try {
        const transfer = new DataTransfer();
        transfer.items.add(new File([blob], 'masked-photo.jpg', { type: 'image/jpeg' }));
        input.files = transfer.files;
        input.setCustomValidity('');
        saved = true;
      } catch { alert('This browser cannot attach the masked photo. Try another browser.'); }
      dialog.close();
    }, 'image/jpeg', 0.9);

    dialog.addEventListener('close', () => {
      if (!saved) { input.value = ''; input.setCustomValidity(''); }
      dialog.remove();
    });
    draw();
    dialog.showModal();
  }
})();