(() => {
    const form = document.querySelector('[data-receipt-selection]');
    if (!form) return;
    const choices = [...form.querySelectorAll('input[name="sale"]')];
    const all = form.querySelector('[data-select-all]');
    const summary = form.querySelector('[data-selection-summary]');
    const submit = form.querySelector('button[type="submit"]');
    const currency = new Intl.NumberFormat('en-IE', { style: 'currency', currency: 'EUR' });
    form.querySelector('[data-select-all-control]').hidden = choices.length === 0;
    const update = () => {
        const selected = choices.filter(choice => choice.checked);
        const cents = selected.reduce((total, choice) => total + Math.round(Number(choice.dataset.balance) * 100), 0);
        summary.textContent = `${selected.length} selected · ${currency.format(cents / 100)}`;
        submit.disabled = selected.length === 0;
        all.checked = choices.length > 0 && selected.length === choices.length;
        all.indeterminate = selected.length > 0 && selected.length < choices.length;
    };
    all.addEventListener('change', () => {
        choices.forEach(choice => { choice.checked = all.checked; });
        update();
    });
    choices.forEach(choice => choice.addEventListener('change', update));
    update();
})();
