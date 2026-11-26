/** The Multi-repo page (MR cockpit): what it shows is exactly what Kriya's `mr.list` / `mr.status` returned; it decides and changes nothing. */
import { fireEvent, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import type { FixtureHostOptions } from '../../providers/fixture';
import { renderWorkspaceShell } from '../../testing/harness';

const goTo = (name: string) => fireEvent.click(within(screen.getByRole('navigation', { name: 'Destinations' })).getByRole('button', { name }));
async function openMr(fixture: FixtureHostOptions = {}) {
  renderWorkspaceShell({ fixture: { workspace: '/fixture/workspace', ...fixture } });
  await screen.findByRole('navigation', { name: 'Destinations' });
  goTo('Multi-repo');
  await screen.findByRole('heading', { name: 'Multi-repository changes' });
}
const change = (prefix: string) => screen.findByRole('region', { name: new RegExp(`^Change ${prefix}`) });

describe('Multi-repo page', () => {
  it('lists every recorded change with its recorded state and repository order, and opens the most recent', async () => {
    await openMr();
    const table = await screen.findByRole('table', { name: 'Multi-repository changes' });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(3);
    expect(rows.map((r) => within(r).getAllByText(/READY_FOR_APPROVAL|APPLIED|RECOVERY_REQUIRED/)[0]!.textContent)).toEqual(['READY_FOR_APPROVAL', 'APPLIED', 'RECOVERY_REQUIRED']);
    expect(rows[1]).toHaveTextContent('commons-lang → commons-text');
    const ready = await change('bbbbbbbbbbbb');
    expect(within(ready).getByText(/Nothing is applied until a person approves the complete set/)).toBeInTheDocument();
  });

  it('shows the backend next steps for a change awaiting approval, each marked as needing a person, with the command to run', async () => {
    await openMr();
    const ready = await change('bbbbbbbbbbbb');
    const steps = within(ready).getByRole('list', { name: 'Next steps' });
    const items = within(steps).getAllByRole('listitem');
    expect(items.map((i) => within(i).getByText(/Approve the complete repository set|Apply the approved set/).textContent)).toEqual(['Approve the complete repository set', 'Apply the approved set']);
    for (const item of items) expect(within(item).getByText('needs a person’s approval')).toBeInTheDocument();
    expect(within(ready).getByText('kriya mr approve <repository> <repository> ...')).toBeInTheDocument();
    expect(within(ready).getByText('MISSING')).toBeInTheDocument();
  });

  it('shows run 9 as APPLIED with a verified set approval, both repositories in order, the promoted artifact and no next step', async () => {
    await openMr();
    fireEvent.click(screen.getByRole('button', { name: 'Show change 9d96f815db13' }));
    const applied = await change('9d96f815db13');
    expect(within(applied).getByText('APPROVED')).toBeInTheDocument();
    const repos = within(within(applied).getByRole('table', { name: 'Repositories' }).querySelector('tbody')!).getAllByRole('row');
    expect(repos.map((r) => within(r).getByText(/^commons-/).textContent)).toEqual(['commons-lang', 'commons-text']);
    expect(repos[1]).toHaveTextContent('5 files');
    expect(within(applied).getByText('org.apache.commons:commons-lang3:3.22.1-SNAPSHOT', { selector: '.mono' })).toBeInTheDocument();
    expect(within(applied).getByText('Nothing further to do: this change has ended.')).toBeInTheDocument();
  });

  it('shows a change needing recovery with the failed repository, its reason code, and an inspect step that needs no approval', async () => {
    await openMr();
    fireEvent.click(screen.getByRole('button', { name: 'Show change cccccccccccc' }));
    const recovery = await change('cccccccccccc');
    expect(within(recovery).getByText(/never claims the set is atomic/)).toBeInTheDocument();
    expect(within(recovery).getAllByText(/FINAL_REGRESSION_BLOCKING/).length).toBeGreaterThan(0);
    const steps = within(recovery).getByRole('list', { name: 'Next steps' });
    expect(within(steps).getByText('Inspect each repository')).toBeInTheDocument();
    expect(within(steps).queryByText('needs a person’s approval')).toBeNull();
  });

  it('offers no way to approve, apply, retry or change anything', async () => {
    await openMr();
    await change('bbbbbbbbbbbb');
    const buttons = screen.getAllByRole('button').map((b) => b.textContent ?? '');
    expect(buttons.filter((t) => /^(approve|apply|retry|recover|prepare|reject)/i.test(t.trim()))).toEqual([]);
  });

  it('says so when no change is recorded, and when Kriya cannot read its record', async () => {
    await openMr({ mrMode: 'none' });
    expect(await screen.findByText(/No multi-repository change is recorded/)).toBeInTheDocument();
  });

  it('shows Kriya’s own reason when the record cannot be read', async () => {
    await openMr({ mrMode: 'unavailable' });
    expect(await screen.findByText(/Kriya could not read its record of multi-repository changes: PermissionError/)).toBeInTheDocument();
  });
});
