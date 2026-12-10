/**
 * DESKTOP-CONFIG-001: the Settings configuration editor. Decision: what the person picks reaches the host's configuration save as exactly that edit, bound to the digest
 * of the document shown; Kriya's answer (saved, qualification still needed) is what the page says; a host without the operation shows no editor.
 */
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderWorkspaceShell } from '../../testing/harness';

const openSettings = async () => {
  await screen.findByRole('navigation', { name: 'Destinations' });
  fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name: 'Settings' }));
};

describe('Settings: configuration editor', () => {
  it('a model switch and a disabled Skill are saved as exactly those edits, bound to the digest shown; Kriya\'s answer is reported', async () => {
    const { host } = renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', configEditor: true } });
    await openSettings();
    const editor = await screen.findByTestId('configuration-editor');
    const select = await within(editor).findByRole('combobox', { name: 'llm model' });
    await waitFor(() => expect(within(select).getByRole('option', { name: 'qwen4:latest' })).toBeInTheDocument()); // the installed models (models.list)
    expect(within(editor).getByText('/fixture/workspace/kriya.yaml')).toBeInTheDocument();
    expect(within(editor).getAllByText('MISSING').length).toBeGreaterThan(0); // Kriya's qualification status, never the page's
    fireEvent.change(select, { target: { value: 'qwen4:latest' } });
    fireEvent.click(within(editor).getByRole('checkbox', { name: 'Skill spring-boot' }));
    fireEvent.click(within(editor).getByRole('button', { name: 'Save configuration' }));
    const saved = await screen.findByTestId('configuration-saved');
    expect(host.configUpdates).toEqual([{ workspace: '/fixture/workspace', base_digest: `sha256:${'a'.repeat(64)}`,
      changes_json: JSON.stringify([{ path: 'llm.model', value: 'qwen4:latest' }, { path: 'skills.disabled', value: ['spring-boot'] }]) }]);
    expect(saved).toHaveTextContent('Configuration saved.');
    expect(saved).toHaveTextContent(/Not every model is qualified for these settings yet; use Qualify/);
    // reloaded from Kriya: the new model is the saved one and Qualify is offered for it
    expect(await screen.findByRole('button', { name: 'Qualify qwen4:latest…' })).toBeInTheDocument(); // the editor re-renders from Kriya's re-read document
    expect(host.calls.filter((c) => c.operation === 'configuration.document')).toHaveLength(2);
  });
  it('a host that does not offer configuration.document shows no editor', async () => {
    renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace' } });
    await openSettings();
    await screen.findByRole('region', { name: 'Recent workspaces' });
    expect(screen.queryByTestId('configuration-editor')).toBeNull();
  });
});
