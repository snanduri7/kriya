/**
 * DESKTOP-ONBOARDING-001: Settings before any project, truthful backend/model status, and the Configure Project card driven by Kriya's
 * project.recommendation answer (never by the built-in defaults). The fixture host stands for the real one; the backend contract is pinned
 * in tests/test_kup_project_init.py.
 */
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { FixtureHostOptions } from '../providers/fixture';
import { renderWorkspaceShell } from '../testing/harness';

const WS = '/fixture/empty';
const AFTER = ['autonomy.mode', 'llm.base_url', 'llm_chain', 'workflow_controller.enabled', 'workflow_controller.mode'];

async function welcome(extra: Partial<FixtureHostOptions> = {}) {
  const mounted = renderWorkspaceShell({ fixture: { workspace: null, ...extra } });
  await screen.findByRole('main', { name: 'Welcome' });
  return mounted.host;
}

async function unconfiguredProject(extra: Partial<FixtureHostOptions> = {}) {
  const mounted = renderWorkspaceShell({ fixture: { workspace: WS, execution: { outcome: 'success', configuration: { fields: [], unconfigured: { fieldsAfterSetup: AFTER } } }, ...extra } });
  await screen.findByRole('navigation', { name: 'Destinations' });
  return { host: mounted.host, card: await screen.findByRole('region', { name: 'Project setup' }) };
}

describe('Settings without a project', () => {
  it('cold launch: the welcome screen offers Settings; it shows the backend identity and the model status, and Back returns', async () => {
    await welcome({ recommendation: 'qualified' });
    fireEvent.click(screen.getByRole('button', { name: 'Settings…' }));
    const page = await screen.findByTestId('global-settings');
    expect(within(page).getByTestId('backend-identity')).toHaveTextContent('Kriya fixture');
    await within(page).findByText('qualified on this computer');
    expect(within(page).getByRole('table', { name: 'Model qualification' })).toHaveTextContent('fixture-coder:30b-kriya-0001');
    expect(page).toHaveTextContent('answering');
    // the host-managed values are shown read-only: no input, no select for them
    expect(within(page).getByLabelText('Kriya executable')).toHaveTextContent('Managed by the host / operator; not editable here.');
    expect(within(page).queryByRole('textbox')).toBeNull();
    fireEvent.click(within(page).getByRole('button', { name: '← Back' }));
    expect(await screen.findByRole('main', { name: 'Welcome' })).toBeInTheDocument();
  });

  it('Kriya > Settings… (Cmd+,) opens the same page with no project open, and the Settings page when one is', async () => {
    const host = await welcome({ recommendation: 'qualified' });
    act(() => host.menu('openSettings'));
    expect(await screen.findByTestId('global-settings')).toBeInTheDocument();
  });

  it('with a project open the command navigates to the Settings page (project navigation unchanged)', async () => {
    const { host } = await unconfiguredProject({ recommendation: 'qualified' });
    act(() => host.menu('openSettings'));
    await waitFor(() => expect(document.querySelector('[data-page]')?.getAttribute('data-page')).toBe('settings'));
    expect(screen.getByRole('navigation', { name: 'Destinations' })).toBeInTheDocument();
    expect(screen.queryByTestId('global-settings')).toBeNull();
  });

  it('a model server that does not answer and unqualified models are said so', async () => {
    await welcome({ recommendation: 'server_down' });
    fireEvent.click(screen.getByRole('button', { name: 'Settings…' }));
    const page = await screen.findByTestId('global-settings');
    await within(page).findByText('not answering');
    expect(page).toHaveTextContent('not qualified on this computer');
    expect(page).toHaveTextContent('RUNTIME_NOT_EXACT');
  });

  it('an older backend without project.recommendation: says so, shows no model as recommended or ready', async () => {
    await welcome();
    fireEvent.click(screen.getByRole('button', { name: 'Settings…' }));
    const page = await screen.findByTestId('global-settings');
    expect(within(page).getByTestId('recommendation-unsupported')).toHaveTextContent('predates the readiness check');
    expect(page.textContent).not.toMatch(/qualified on this computer|fixture-model:7b/);
  });
});

describe('Configure Project from the recommendation', () => {
  it('shows the qualified profile Kriya will write - not the built-in defaults - with the exact document, qualification and Skills', async () => {
    const { card } = await unconfiguredProject({ recommendation: 'qualified' });
    await within(card).findByTestId('setup-qualification'); expect(card).toHaveTextContent('fixture-coder:30b-kriya-0001');
    expect(card).toHaveTextContent('fixture-fallback:35b-kriya-0002');
    expect(card.textContent).not.toContain('fixture-model:7b'); // the default model the folder would otherwise run on
    expect(within(card).getByTestId('setup-qualification')).toHaveTextContent('qualified');
    expect(within(card).getByTestId('setup-document')).toHaveTextContent('runtime_profile: production');
    expect(await within(card).findByTestId('setup-skills')).toHaveTextContent(/spring-boot/);
    expect(within(card).getByRole('button', { name: 'Create Project Configuration' })).toBeEnabled();
  });

  it('unqualified models: Create is disabled with the reason and a way to check again; nothing is asked of the host', async () => {
    const { host, card } = await unconfiguredProject({ recommendation: 'unqualified' });
    expect(await within(card).findByTestId('setup-blocked')).toHaveTextContent('cannot run on this computer');
    expect(within(card).getByTestId('setup-qualification')).toHaveTextContent('STALE');
    const create = within(card).getByRole('button', { name: 'Create Project Configuration' });
    expect(create).toBeDisabled();
    fireEvent.click(create);
    expect(host.exec!.setups).toEqual([]);
  });

  it('an older backend: no model is presented as recommended; Create stays available because Kriya checks the models when it writes', async () => {
    const { card } = await unconfiguredProject();
    expect(within(card).getByTestId('setup-unsupported')).toHaveTextContent('still checks that the models are qualified');
    expect(card.textContent).not.toMatch(/fixture-model:7b|fixture-fallback:3b/);
    expect(within(card).getByRole('button', { name: 'Create Project Configuration' })).toBeEnabled();
  });

  it('MODELS_NOT_QUALIFIED (owner ruling 2026-12-03): no Ready, Start Run off, Kriya\'s blocker in its words with its code, and the Configure card offered', async () => {
    const message = 'this folder has no Kriya configuration, and the default models a run here would use are not qualified on this computer: qwen3-coder:30b is MISSING. Create the project configuration Kriya recommends (Configure this project), or qualify the models with `kriya model qualify --model <model>`, then check again.';
    const { card } = await unconfiguredProject({ recommendation: 'qualified', execution: { outcome: 'success', configuration: { fields: [], unconfigured: { fieldsAfterSetup: AFTER } }, facts: { blockers: [{ code: 'MODELS_NOT_QUALIFIED', message }] } } });
    const alert = await screen.findByText(/default models a run here would use are not qualified/);
    expect(alert.closest('[role="alert"]')).toHaveTextContent('Cannot start a run');
    expect(alert.closest('[role="alert"]')).toHaveTextContent('(MODELS_NOT_QUALIFIED)');
    expect(screen.queryByText('✓ Ready')).toBeNull();
    expect(screen.getByText('Cannot start')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Engineering goal'), { target: { value: 'Add a clamp function.' } });
    expect(screen.getByRole('button', { name: 'Start Run' })).toBeDisabled();
    await within(card).findByTestId('setup-qualification');
    expect(within(card).getByRole('button', { name: 'Create Project Configuration' })).toBeEnabled();
    // DESKTOP-SETUP-CARD-WORDING-001: the card no longer says a run simply uses the built-in defaults - it says they run only when qualified here
    expect(card).toHaveTextContent("Until then, a run here uses Kriya's built-in defaults.");
    expect(card).not.toHaveTextContent('built-in defaults, not this configuration');
  });

  it('MODEL-QUALIFICATION-ADVISORY-001: a model caution is shown beside Start Run and does not stop the start', async () => {
    const caution = 'Model caution: qwen4:latest did not pass every qualification case (over_context_refusal: FAIL (not refused: the server reported evaluating the whole 81928-token prompt beyond the configured 65536-token window - served, not truncated, by its own count (not recall-verified))).';
    await unconfiguredProject({ recommendation: 'qualified', execution: { outcome: 'success', configuration: { fields: [], unconfigured: { fieldsAfterSetup: AFTER } }, facts: { cautions: [caution] } } });
    const note = (await screen.findByText(/qwen4:latest did not pass every qualification case/)).closest('[role="note"]');
    expect(note).toHaveTextContent('A run can start, but');
    expect(screen.getByText('✓ Ready, with a warning')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Engineering goal'), { target: { value: 'Add a clamp function.' } });
    expect(screen.getByRole('button', { name: 'Start Run' })).toBeEnabled();
  });

  it("a refusal because the models stopped being qualified after the preview is explained in words", async () => {
    const { card } = await unconfiguredProject({ recommendation: 'qualified', execution: { outcome: 'success', configuration: { fields: [], unconfigured: { fieldsAfterSetup: AFTER, fault: { code: 'INVALID_REQUEST', message: 'not qualified', reason: 'model_not_qualified' } } } } });
    await within(card).findByTestId('setup-qualification'); expect(card).toHaveTextContent('fixture-coder:30b-kriya-0001');
    fireEvent.click(within(card).getByRole('button', { name: 'Create Project Configuration' }));
    expect(await screen.findByText(/The recommended models cannot run on this computer right now, so nothing was written/)).toBeInTheDocument();
  });
});
