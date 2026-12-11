import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App, type AppDriver } from '@kriya-ui/shared';
import '@kriya-ui/shared/src/styles.css';
import { ElectronHostAdapter, type KriyaHostBridge } from './ElectronHostAdapter';

declare global { interface Window { kriyaHost: KriyaHostBridge; __kriyaDriver?: AppDriver } }

async function start() {
  // Build-time choice. The Run Cockpit IS the product (M1 inspector retired from shipped UI, owner decision Q-4, parity in 08_M7). The inspector
  // exists only in an explicit legacy build (`npm run build:inspector-legacy`, VITE_KRIYA_UI=inspector), for the M1 evidence tests; there is no runtime route to it.
  if (import.meta.env.VITE_KRIYA_UI !== 'inspector') {
    const { startCockpit } = await import('./cockpit');
    await startCockpit(window.kriyaHost);
    return;
  }
  const host = await ElectronHostAdapter.create(window.kriyaHost);
  const measure = window.kriyaHost.measureMode;
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <App host={host} exposeDriver={measure ? (d) => { window.__kriyaDriver = d; } : undefined} />
    </StrictMode>,
  );
}
// The static startup screen (index.html) stays until the first render replaces it. If starting fails, it says so instead of spinning forever.
start().catch((error: unknown) => {
  const text = document.getElementById('ck-boot-text');
  if (text) { text.className = 'ck-boot-error'; text.textContent = `Kriya could not start: ${error instanceof Error ? error.message : String(error)}`; }
  document.querySelector('.ck-boot-spinner')?.remove();
});
