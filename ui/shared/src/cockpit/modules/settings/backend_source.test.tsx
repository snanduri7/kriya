/**
 * Settings -> This computer, backend provenance (owner GO 2026-12-03): host facts shown as they are; the ONE action is "Use the Bundled Backend", offered only for
 * an operator override and only once the bundled backend verified; its answer (including every refusal) is shown in the host's words.
 */
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { BackendProvenance, UseBundledBackendResult } from '../../core';
import { BackendSource } from './HostStatus';

const BUNDLED_OK: BackendProvenance['bundled'] = { available: true, problem: null, versionLine: 'Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46)', commit: 'e754519', tree: '8ebc623b6c46', python: '3.14.10', signature: 'ad hoc (this Mac)', manifestSha256: 'a'.repeat(64) };
const BUNDLED_BAD: BackendProvenance['bundled'] = { available: false, problem: 'bundled backend file x differs from its manifest', versionLine: null, commit: null, tree: null, python: null, signature: null, manifestSha256: null };
const OVERRIDE = '/Users/me/kriya-backend-e754519/venv/bin/kriya';

describe('BackendSource', () => {
  it('bundled and verified: says so with its identity; no action is offered', () => {
    render(<BackendSource provenance={{ source: 'bundled', override: null, executable: '/A/kriya', problem: null, bundled: BUNDLED_OK }} switchToBundled={async () => { throw new Error('never'); }} />);
    expect(screen.getByTestId('backend-source')).toHaveTextContent('bundled with Kriya');
    expect(screen.getByTestId('bundled-backend')).toHaveTextContent('Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46) · Python 3.14.10 · signature ad hoc (this Mac) · verified against its manifest');
    expect(screen.queryByTestId('use-bundled-backend')).toBeNull();
  });
  it('bundled but refused: the reason is shown, as the host problem too', () => {
    render(<BackendSource provenance={{ source: 'bundled', override: null, executable: null, problem: 'the Kriya backend bundled with this application cannot be used: bundled backend file x differs from its manifest', bundled: BUNDLED_BAD }} switchToBundled={null} />);
    expect(screen.getByTestId('backend-source')).toHaveTextContent('bundled backend unavailable');
    expect(screen.getByTestId('bundled-backend')).toHaveTextContent('cannot be used: bundled backend file x differs from its manifest');
    expect(screen.getByRole('alert')).toHaveTextContent(/cannot be used/);
  });
  it('an operator override: its path, and the one way back - which the host answers', async () => {
    const calls: string[] = [];
    const answer: UseBundledBackendResult = { ok: true, code: null, message: 'Kriya now uses Kriya 0.1.0 (commit e754519, tree 8ebc623b6c46), bundled with this application. Previous settings: /s.before-bundled-X', backup: '/s.before-bundled-X' };
    render(<BackendSource provenance={{ source: 'override', override: OVERRIDE, executable: OVERRIDE, problem: null, bundled: BUNDLED_OK }} switchToBundled={async () => { calls.push('use'); return answer; }} />);
    expect(screen.getByTestId('backend-source')).toHaveTextContent(`set on this computer ${OVERRIDE}`);
    const button = screen.getByRole('button', { name: 'Use the Bundled Backend' });
    expect(button).toBeEnabled();
    fireEvent.click(button);
    expect(await screen.findByTestId('use-bundled-result')).toHaveTextContent(`${answer.message}. Restarting Kriya…`);
    expect(calls).toEqual(['use']);
    expect(button).toBeDisabled(); // no second change while Kriya restarts
  });
  it('a refusal is shown with its code and nothing claims success', async () => {
    render(<BackendSource provenance={{ source: 'override', override: OVERRIDE, executable: OVERRIDE, problem: null, bundled: BUNDLED_OK }} switchToBundled={async () => ({ ok: false, code: 'CONFIRMATION_DECLINED', message: 'not confirmed; nothing was changed', backup: null })} />);
    fireEvent.click(screen.getByRole('button', { name: 'Use the Bundled Backend' }));
    expect(await screen.findByTestId('use-bundled-result')).toHaveTextContent('Not changed (CONFIRMATION_DECLINED): not confirmed; nothing was changed');
    expect(screen.getByRole('button', { name: 'Use the Bundled Backend' })).toBeEnabled();
  });
  it('the button stays off while the bundled backend is unverified or refused', () => {
    for (const bundled of [null, BUNDLED_BAD]) {
      const { unmount } = render(<BackendSource provenance={{ source: 'override', override: OVERRIDE, executable: OVERRIDE, problem: null, bundled }} switchToBundled={async () => { throw new Error('never'); }} />);
      expect(screen.getByRole('button', { name: 'Use the Bundled Backend' })).toBeDisabled();
      unmount();
    }
  });
  it('a development host or a host without provenance shows nothing', () => {
    const { container } = render(<BackendSource provenance={null} switchToBundled={null} />);
    expect(container).toBeEmptyDOMElement();
    const dev = render(<BackendSource provenance={{ source: 'development', override: null, executable: null, problem: null, bundled: null }} switchToBundled={null} />);
    expect(dev.container).toBeEmptyDOMElement();
  });
});
