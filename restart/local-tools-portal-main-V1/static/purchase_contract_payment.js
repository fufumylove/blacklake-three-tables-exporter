for (const kind of document.querySelectorAll('select[data-payment-total]')) {
    const form = kind.form;
    const { amount, percent, basis } = form.elements;
    const total = toUnits(kind.dataset.paymentTotal, 2);
    const submit = form.querySelector('button');
    const hint = form.querySelector('[data-shipping-hint]');
    let depositAmount = amount.value;
    function toUnits(value, digits) {
        if (!new RegExp('^\\d+(?:\\.\\d{0,' + digits + '})?$').test(value)) return null;
        const [whole, fraction = ''] = value.split('.');
        return BigInt(whole + fraction.padEnd(digits, '0'));
    }
    function display(value, digits) {
        const text = value.toString().padStart(digits + 1, '0');
        return text.slice(0, -digits) + '.' + text.slice(-digits);
    }
    function syncPercent() {
        const cents = toUnits(amount.value, 2);
        percent.value = cents === null || !total ? '' : display((cents * 1000000n + total / 2n) / total, 4);
        basis.value = 'amount';
    }
    function selectStage() {
        const deposit = kind.value === 'deposit';
        percent.closest('label').style.display = deposit ? '' : 'none';
        percent.disabled = !deposit;
        amount.readOnly = !deposit;
        amount.value = deposit ? depositAmount : kind.dataset.balance;
        if (deposit) syncPercent();
        const blocked = !deposit && kind.dataset.shipped !== 'yes';
        hint.hidden = !blocked;
        submit.disabled = blocked;
    }
    amount.addEventListener('input', () => {
        depositAmount = amount.value;
        syncPercent();
    });
    percent.addEventListener('input', () => {
        const rate = toUnits(percent.value, 4);
        amount.value = rate === null ? '' : display((total * rate + 500000n) / 1000000n, 2);
        depositAmount = amount.value;
        basis.value = 'percent';
    });
    kind.addEventListener('change', selectStage);
    selectStage();
}
