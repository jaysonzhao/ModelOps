(() => {
    const panel = document.getElementById('configiq-preview');
    if (!panel) return;
    const byId = id => document.getElementById('configiq-' + id);
    const wizard = panel.closest('.wizard-form');
    const field = name => wizard.elements.namedItem(name);
    const button = byId('request');
    const status = byId('status');
    const result = byId('result');
    let activeRequest = null;
    let attempted = false;

    function sizingModel() {
        if (field('model-source').value !== 'huggingface') return byId('model').value.trim();
        return field('model-id').value.trim()
            .replace(/^(?:https:\/\/huggingface\.co\/|hf:\/\/)/i, '')
            .replace(/\/$/, '');
    }

    function workload() {
        const rate = field('request-rate').value.trim();
        return {
            loadKey: rate ? 'target_request_rate' : 'target_concurrency',
            loadValue: rate || field('concurrency').value.trim(),
            ttft: field('target-ttft').value.trim() || '10000',
        };
    }

    function updateInputs() {
        const hf = field('model-source').value === 'huggingface';
        byId('alternate').hidden = hf;
        const target = workload();
        const load = target.loadKey === 'target_request_rate' ? 'requests/s' : 'concurrent requests';
        const ttftSource = field('target-ttft').value.trim() ? '' : ' (preview default)';
        byId('workload').textContent = 'Workload: ' + (target.loadValue || '—') + ' ' + load +
            ', target time to first token ' + target.ttft + ' ms' + ttftSource +
            '. Edit these targets in the Workload step.';
    }

    function positive(raw, label, integer = false) {
        const value = Number(raw);
        if (!Number.isFinite(value) || value <= 0 || value > Number.MAX_SAFE_INTEGER ||
            (integer && !Number.isSafeInteger(value))) {
            throw new Error('Enter a positive ' + (integer ? 'whole number' : 'number') + ' for ' + label + '.');
        }
        return value;
    }

    function payload() {
        const model = sizingModel();
        const part = '[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,94}[A-Za-z0-9_])?';
        if (!new RegExp('^(?:' + part + '/)?' + part + '$').test(model) ||
            /^(?:hf_|sk-|gh[pousr]_|github_pat_|glpat-)/i.test(model) ||
            /^(?:AKIA|ASIA)[0-9A-Z]{16}$/.test(model) ||
            model.includes('..') || model.includes('--') || model.endsWith('.git')) {
            const hint = field('model-source').value === 'huggingface' ? ' or a simple Hugging Face repository URL' : '';
            throw new Error('Enter a Hugging Face model ID' + hint + '.');
        }
        const system = byId('system').value.trim();
        if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$/.test(system)) {
            throw new Error('Enter a ConfigIQ GPU system ID, such as h200_sxm.');
        }
        const target = workload();
        const concurrency = target.loadKey === 'target_concurrency';
        return {
            model_path: model,
            system,
            isl: positive(byId('isl').value, 'input tokens', true),
            osl: positive(byId('osl').value, 'output tokens', true),
            tpot: positive(byId('tpot').value, 'time per output token'),
            ttft: positive(target.ttft, 'target TTFT in the Workload step'),
            [target.loadKey]: positive(target.loadValue, (concurrency ? 'concurrency' : 'request rate') + ' in the Workload step', concurrency),
        };
    }

    const format = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 });
    function quantity(value, unit = '') {
        return Number.isFinite(value) ? format.format(value) + (unit ? ' ' + unit : '') : null;
    }

    function showRecommendation(data) {
        const { recommendation: layout, performance = {}, throughput = {}, metadata = {} } = data;
        const list = document.createElement('dl');
        function row(label, value) {
            if (value === null || value === undefined || value === '') return;
            const key = document.createElement('dt');
            const cell = document.createElement('dd');
            key.textContent = label;
            cell.textContent = value;
            list.append(key, cell);
        }
        row('Model', metadata.modelPath);
        row('GPU system', metadata.system);
        row('Total GPUs', quantity(layout.gpusNeeded));
        row('GPUs per replica', quantity(layout.gpusPerReplica));
        row('Replicas', quantity(layout.replicasNeeded));
        row('Serving mode', ({ agg: 'Aggregated', disagg: 'Disaggregated' })[data.mode] || data.mode);
        row('Tensor parallel size', quantity(layout.tensorParallelSize));
        row('Pipeline parallel size', quantity(layout.pipelineParallelSize));
        row('Data parallel size', quantity(layout.dataParallelSize));
        row('Context parallel size', quantity(layout.contextParallelSize));
        row('Batch size', quantity(layout.batchSize));
        for (const [phase, title] of [['prefill', 'Prefill'], ['decode', 'Decode'], ['encode', 'Encode']]) {
            const pool = data.phases?.[phase];
            if (pool) {
                row(title + ' workers', quantity(pool.workers));
                row(title + ' GPUs per worker', quantity(pool.gpusPerWorker));
            }
        }
        row('Time to first token', quantity(performance.ttftLatencyMs, 'ms'));
        row('Time per output token', quantity(performance.tpotMs, 'ms/token'));
        row('Request latency', quantity(performance.requestLatencyMs, 'ms'));
        row('Estimated throughput', quantity(throughput.tokensPerSecond, 'tokens/s'));
        row('Achieved concurrency', quantity(data.concurrencyTarget?.achieved ?? performance.concurrency));
        if (data.concurrencyTarget?.met !== undefined) row('Concurrency target met', data.concurrencyTarget.met ? 'Yes' : 'No');
        if (data.memoryAvailable) row('Peak memory per GPU', quantity(data.memory?.value, data.memory?.unit));
        row('Simulator', data.simulator);
        row('Engine version', data.engineVersion);
        row('Request ID', data.requestId);
        result.append(list);
        if (Array.isArray(data.warnings) && data.warnings.length) {
            const heading = document.createElement('h4');
            heading.textContent = 'Warnings';
            const warnings = document.createElement('ul');
            for (const warning of data.warnings) {
                if (typeof warning?.message !== 'string') continue;
                const item = document.createElement('li');
                item.textContent = warning.message;
                warnings.append(item);
            }
            if (warnings.childElementCount) result.append(heading, warnings);
        }
    }

    function invalidate() {
        updateInputs();
        if (!attempted) return;
        if (activeRequest) activeRequest.abort();
        activeRequest = null;
        button.disabled = false;
        result.replaceChildren();
        status.textContent = 'Sizing inputs changed. Get a new recommendation.';
    }

    async function recommend() {
        if (activeRequest) return;
        attempted = true;
        result.replaceChildren();
        let body;
        try {
            body = payload();
        } catch (error) {
            status.textContent = error.message;
            return;
        }
        const controller = new AbortController();
        activeRequest = controller;
        const timer = setTimeout(() => controller.abort(), 110000);
        button.disabled = true;
        status.textContent = 'Getting a recommendation from ConfigIQ…';
        try {
            const response = await fetch(panel.dataset.endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify(body),
                signal: controller.signal,
            });
            const data = await response.json();
            if (activeRequest !== controller) return;
            if (!response.ok || data?.status === 'failed') {
                const error = data?.error || {};
                const fallbacks = {
                    MODEL_NOT_FOUND: 'ConfigIQ could not resolve this model ID.',
                    AISIM_NO_CONFIGURATION: 'No matching configuration was found.',
                    AISIM_UNSUPPORTED: 'ConfigIQ does not support this model, system or workload combination.',
                    AISIM_BUSY: 'ConfigIQ is busy. Try again shortly.',
                    AISIM_TIMEOUT: 'ConfigIQ did not finish before the recommendation timeout.',
                    AISIM_UNAVAILABLE: 'The ConfigIQ recommendation service is unavailable.',
                };
                const message = typeof error.message === 'string' ? error.message :
                    (fallbacks[error.code] || 'The recommendation could not be completed.');
                status.textContent = message + (error.code ? ' (' + error.code + ')' : '');
                return;
            }
            if (data?.status !== 'completed' || !(data.recommendation?.gpusNeeded > 0)) {
                throw new Error('Invalid ConfigIQ response');
            }
            showRecommendation(data);
            status.textContent = 'Estimated GPU configuration';
        } catch (error) {
            if (activeRequest !== controller) return;
            result.replaceChildren();
            status.textContent = controller.signal.aborted ? 'ConfigIQ timed out. Try again.' :
                'Could not read the ConfigIQ recommendation. Try again.';
        } finally {
            clearTimeout(timer);
            if (activeRequest === controller) {
                activeRequest = null;
                button.disabled = false;
            }
        }
    }

    for (const name of ['model-source', 'model-id', 'concurrency', 'request-rate', 'target-ttft']) {
        const element = field(name);
        element.addEventListener('input', invalidate);
        element.addEventListener('change', invalidate);
    }
    for (const input of panel.querySelectorAll('input')) input.addEventListener('input', invalidate);
    button.addEventListener('click', recommend);
    byId('inputs').addEventListener('submit', event => {
        event.preventDefault();
    });
    updateInputs();
})();
