import { app } from '../../../scripts/app.js';
import { api } from '../../../scripts/api.js';

app.registerExtension({
    name: 'dsh.manual_gpu_queue',
    async setup() {
        const fetchApi = api.fetchApi;
        api.fetchApi = function (route, options) {
            if (route !== '/prompt' || options?.method !== 'POST' || location.origin !== 'http://127.0.0.1:8188') {
                return fetchApi.call(this, route, options);
            }
            return fetch('http://127.0.0.1:8199/api/manual/prompt', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: options.body,
                signal: options.signal,
            });
        };
    },
});
