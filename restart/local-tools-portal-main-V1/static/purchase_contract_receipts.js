document.querySelectorAll('[data-receipt-upload]').forEach(form => {
  const input = form.querySelector('input[type=file]');
  const preview = form.querySelector('.pc-receipt-selection');
  let imageUrl;
  input.addEventListener('change', () => {
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    preview.hidden = true;
    preview.removeAttribute('src');
    input.setCustomValidity('');
    const file = input.files[0];
    if (!file) return;
    if (!['image/png', 'image/jpeg'].includes(file.type) || file.size > 20 * 1024 * 1024) {
      input.setCustomValidity('请选择不超过 20 MB 的 PNG 或 JPG 图片。');
      input.reportValidity();
      return;
    }
    imageUrl = URL.createObjectURL(file);
    preview.src = imageUrl;
    preview.hidden = false;
  });
});
