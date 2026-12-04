(() => {
    const panel = document.getElementById('modelguard-preview');
    if (!panel) return;

    const byId = id => document.getElementById('modelguard-' + id);
    const wizard = panel.closest('.wizard-form');
    const field = name => wizard.elements.namedItem(name);
    const alternate = byId('alternate');
    const explicitModel = byId('model-id');
    const useCase = byId('use-case');
    const mau = byId('mau');
    const button = byId('request');
    const status = byId('status');
    const stale = byId('stale');
    const result = byId('result');
    let attempted = false;
    let generation = 0;
    let activeRequest = null;
    let resultSnapshot = null;
    let resultIsStale = false;

    function normalizedModelId() {
        let value;
        if (field('model-source').value === 'huggingface') {
            const raw = field('model-id').value.trim();
            if (/^https:\/\//i.test(raw)) {
                let parsed;
                try {
                    parsed = new URL(raw);
                } catch {
                    throw new Error('Enter a canonical Hugging Face model ID or repository URL.');
                }
                if (parsed.protocol !== 'https:' || parsed.hostname.toLowerCase() !== 'huggingface.co'
                    || parsed.username || parsed.password || parsed.search || parsed.hash || /%/.test(parsed.pathname)) {
                    throw new Error('Use a credential-free Hugging Face model page URL without query or fragment data.');
                }
                if (!/^\/[^/]+\/[^/]+\/?$/.test(parsed.pathname)) {
                    throw new Error('Use the root Hugging Face model page URL, without a tree or file path.');
                }
                value = parsed.pathname.slice(1).replace(/\/$/, '');
            } else if (/^hf:\/\//i.test(raw)) {
                value = raw.slice(5).replace(/\/$/, '');
            } else {
                if (raw.includes('://')) throw new Error('Enter a canonical Hugging Face model ID or repository URL.');
                value = raw;
            }
        } else {
            value = explicitModel.value.trim();
        }

        const parts = value.split('/');
        const validPart = (part, pattern) => part.length <= 96 && /^[A-Za-z0-9_]/.test(part)
            && /[A-Za-z0-9_]$/.test(part) && pattern.test(part);
        if (value.length > 193 || parts.length !== 2
            || !validPart(parts[0], /^[A-Za-z0-9_-]+$/)
            || !validPart(parts[1], /^[A-Za-z0-9_.-]+$/)
            || value.includes('..') || value.includes('--') || parts[1].toLowerCase().endsWith('.git')) {
            throw new Error('Enter a canonical organization/model ID for the model to check.');
        }
        return value;
    }

    function payload() {
        const body = { model_id: normalizedModelId(), use_case: useCase.value };
        const rawMau = mau.value.trim();
        if (rawMau !== '') {
            const number = Number(rawMau);
            if (!Number.isSafeInteger(number) || number < 0) {
                throw new Error('Enter a whole number of monthly active users, or leave it blank.');
            }
            body.mau = number;
        }
        return body;
    }

    function updateSource() {
        const isHuggingFace = field('model-source').value === 'huggingface';
        alternate.hidden = isHuggingFace;
        explicitModel.setAttribute('aria-describedby', 'modelguard-model-help');
    }

    function inputSnapshot() {
        return JSON.stringify([
            field('model-source').value,
            field('model-id').value,
            field('source-revision').value,
            field('source-sha256').value,
            explicitModel.value,
            useCase.value,
            mau.value,
        ]);
    }

    function make(tag, text, className) {
        const element = document.createElement(tag);
        if (text !== undefined) element.textContent = text;
        if (className) element.className = className;
        return element;
    }

    function showResult(data, requestBody) {
        const scan = data?.scan;
        const model = scan?.models?.[0];
        const issues = scan?.issues;
        const summary = scan?.summary;
        if (data?.status !== 'completed' || !model || scan.models.length !== 1
            || model.id !== requestBody.model_id || !Array.isArray(issues) || !summary
            || typeof model.name !== 'string' || typeof model.filePath !== 'string'
            || (model.resolvedLicense !== undefined && typeof model.resolvedLicense !== 'string')
            || summary.totalModels !== 1 || !Number.isInteger(summary.compliant)
            || !Number.isInteger(summary.warnings) || !Number.isInteger(summary.violations)
            || summary.compliant + summary.warnings + summary.violations !== 1
            || issues.some(issue => !['error', 'warning', 'info'].includes(issue?.severity)
                || issue?.modelId !== requestBody.model_id
                || typeof issue?.category !== 'string' || typeof issue?.message !== 'string'
                || typeof issue?.recommendation !== 'string')) {
            throw new Error('The license checker returned an incomplete report.');
        }

        const findingCounts = { error: 0, warning: 0, info: 0 };
        for (const issue of issues) findingCounts[issue.severity] += 1;
        const hasErrors = findingCounts.error > 0;
        const warningModels = findingCounts.warning > 0 && !hasErrors ? 1 : 0;
        if (summary.violations !== (hasErrors ? 1 : 0)
            || summary.warnings !== warningModels
            || summary.compliant !== (hasErrors || warningModels ? 0 : 1)) {
            throw new Error('The license checker returned inconsistent summary counts.');
        }
        const unknown = !model.resolvedLicense || issues.some(issue => issue.category === 'unknown_license');
        let verdict;
        if (summary.violations > 0) verdict = 'Violations found';
        else if (unknown) verdict = 'License needs manual review';
        else if (summary.warnings > 0 || findingCounts.warning > 0) verdict = 'Review required';
        else verdict = 'No issues detected by ModelGuard';

        const root = document.createDocumentFragment();
        root.append(make('h3', verdict));
        const details = document.createElement('dl');
        const row = (label, value) => {
            const term = make('dt', label);
            const description = make('dd', value);
            details.append(term, description);
        };
        row('Model ID', model.id);
        row('Resolved license', model.resolvedLicense || 'Unknown');
        row('Checked at', scan.timestamp || 'Unavailable');
        row('Use case', requestBody.use_case);
        row('MAU assessment', !requestBody.mau || requestBody.mau === 0
            ? 'MAU limit not assessed'
            : `${requestBody.mau.toLocaleString()} MAU supplied; applicable ModelGuard MAU rules are included in findings`);
        row('Models without error or warning findings', String(summary.compliant));
        row('Models with warnings', String(summary.warnings));
        row('Models with violations', String(summary.violations));
        root.append(details);

        const counts = make('p', `Findings: ${findingCounts.error} errors, ${findingCounts.warning} warnings, ${findingCounts.info} information.`);
        counts.className = 'modelguard-counts';
        root.append(counts);

        if (issues.length) {
            root.append(make('h4', 'Findings'));
            const list = document.createElement('ul');
            list.className = 'modelguard-findings';
            for (const issue of issues) {
                const item = document.createElement('li');
                item.append(make('strong', `${issue.severity}: ${issue.category}`));
                item.append(make('p', issue.message));
                item.append(make('p', `Recommendation: ${issue.recommendation}`));
                const technical = document.createElement('details');
                technical.append(make('summary', 'Technical details'));
                technical.append(make('p', `Synthetic input: ${issue.filePath || model.filePath || 'model.py'}${issue.line ? `:${issue.line}` : ''}`));
                item.append(technical);
                list.append(item);
            }
            root.append(list);
        } else {
            root.append(make('p', 'No findings were emitted by the configured ModelGuard rules.'));
        }

        const provenance = data.provenance || {};
        const sourceDetails = document.createElement('details');
        sourceDetails.append(make('summary', 'Scanner provenance'));
        const sourceList = document.createElement('dl');
        for (const [label, value] of [
            ['Preview type', provenance.mode],
            ['ModelGuard source revision', provenance.sourceRevision],
            ['ModelOps overlay revision', provenance.overlayRevision],
            ['License database SHA-256', provenance.licenseDatabaseSha256],
        ]) {
            if (typeof value === 'string') {
                sourceList.append(make('dt', label), make('dd', value));
            }
        }
        sourceDetails.append(sourceList);
        root.append(sourceDetails);
        result.replaceChildren(root);
    }

    function invalidate() {
        updateSource();
        if (!attempted) return;
        generation += 1;
        if (activeRequest) activeRequest.abort();
        activeRequest = null;
        button.disabled = false;
        if (result.childElementCount > 0 && resultSnapshot !== null) resultIsStale = true;
        stale.hidden = !resultIsStale;
        status.textContent = 'Inputs changed — run the check again.';
    }

    async function checkLicense() {
        if (activeRequest) return;
        attempted = true;
        let body;
        try {
            body = payload();
        } catch (error) {
            status.textContent = error instanceof Error ? error.message : 'Check the model ID and license inputs.';
            return;
        }

        const requestGeneration = ++generation;
        const requestSnapshot = inputSnapshot();
        const controller = new AbortController();
        activeRequest = controller;
        const timeout = setTimeout(() => controller.abort(), 25000);
        stale.hidden = !resultIsStale;
        button.disabled = true;
        status.textContent = 'Checking the model ID with ModelGuard…';
        try {
            const response = await fetch(panel.dataset.endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify(body),
                signal: controller.signal,
            });
            const data = await response.json();
            if (requestGeneration !== generation) return;
            if (!response.ok || data?.status === 'failed') {
                const code = data?.error?.code;
                const messages = {
                    NOT_CONFIGURED: 'License checker is not configured.',
                    MODELGUARD_AUTH_FAILED: 'License checker credentials need administrator attention.',
                    MODELGUARD_BUSY: 'License checker is busy. Try again shortly.',
                    MODELGUARD_TIMEOUT: 'The license check timed out. Try again.',
                    MODELGUARD_INVALID_RESPONSE: 'License checker returned an incomplete report.',
                    MODELGUARD_ENDPOINT_MISSING: 'License checker needs an administrator update.',
                    MODELGUARD_UNAVAILABLE: 'The license checker is unavailable.',
                    INVALID_ORIGIN: 'Reload the intake page and try again.',
                    INVALID_REQUEST: 'Check the model ID, use case, and MAU values.',
                };
                const message = messages[code] || 'The license check could not be completed.';
                status.textContent = `${message}${code ? ` (${code})` : ''}`;
                return;
            }
            if (requestSnapshot !== inputSnapshot()) {
                resultIsStale = true;
                stale.hidden = result.childElementCount === 0;
                status.textContent = 'Inputs changed — run the check again.';
                return;
            }
            showResult(data, body);
            resultSnapshot = requestSnapshot;
            resultIsStale = false;
            stale.hidden = true;
            status.textContent = 'License preview completed. Verify the underlying license terms before approval.';
        } catch (error) {
            if (requestGeneration !== generation) return;
            status.textContent = controller.signal.aborted
                ? 'The license check timed out. Try again.'
                : 'The license checker is unavailable or returned an unreadable response.';
        } finally {
            clearTimeout(timeout);
            if (requestGeneration === generation) {
                activeRequest = null;
                button.disabled = false;
            }
        }
    }

    const inputs = [
        ...['model-source', 'model-id', 'source-revision', 'source-sha256'].map(field),
        explicitModel, useCase, mau,
    ];
    for (const input of inputs) {
        input.addEventListener('input', invalidate);
        input.addEventListener('change', invalidate);
    }
    button.addEventListener('click', checkLicense);
    document.getElementById('modelguard-inputs').addEventListener('submit', event => event.preventDefault());
    updateSource();
})();
