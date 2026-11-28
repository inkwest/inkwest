import { describe, it, expect, vi } from 'vitest';
import { act, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { SkillsManager, type ManagedSkill } from './SkillsManager';

const skills: ManagedSkill[] = [
  { id: '1', name: 'alpha', description: 'first', content: 'c', is_active: true },
  { id: '2', name: 'beta', description: 'second', content: 'c', is_active: false, is_override: true },
];

// jsdom lacks Blob.text(); every target browser has it.
const mdFile = (md: string, name: string, type: string) =>
  Object.assign(new File([md], name, { type }), { text: () => Promise.resolve(md) });

function setup(props: Partial<React.ComponentProps<typeof SkillsManager>> = {}) {
  const onCreate = vi.fn().mockResolvedValue(undefined);
  const onUpdate = vi.fn().mockResolvedValue(undefined);
  const onDelete = vi.fn().mockResolvedValue(undefined);
  const onOverride = vi.fn().mockResolvedValue(undefined);
  render(
    <SkillsManager
      skills={skills}
      onCreate={onCreate}
      onUpdate={onUpdate}
      onDelete={onDelete}
      onOverride={onOverride}
      {...props}
    />
  );
  return { onCreate, onUpdate, onDelete, onOverride };
}

describe('SkillsManager', () => {
  it('renders the skills', () => {
    setup();
    expect(screen.getByText('alpha')).toBeInTheDocument();
    expect(screen.getByText('beta')).toBeInTheDocument();
  });

  it('shows the override badge only when enabled', () => {
    setup({ showOverrideBadge: true });
    expect(screen.getByText('override')).toBeInTheDocument();
  });

  it('hides the override badge by default', () => {
    setup();
    expect(screen.queryByText('override')).not.toBeInTheDocument();
  });

  it('toggling status calls onUpdate with the inverted is_active', async () => {
    const user = userEvent.setup();
    const { onUpdate } = setup();
    await user.click(screen.getByText('Active')); // alpha is active → toggling sets false
    expect(onUpdate).toHaveBeenCalledWith('1', { is_active: false });
  });

  it('creating a skill submits its content', async () => {
    const user = userEvent.setup();
    const { onCreate } = setup();
    await user.click(screen.getByText('Add Skill'));
    const textarea = screen.getByLabelText('SKILL.md');
    await user.type(textarea, '---\nname: x\n---\nbody');
    await user.click(screen.getByText('Create'));
    expect(onCreate).toHaveBeenCalledWith('---\nname: x\n---\nbody');
  });

  it('loading a .md file fills the editor and submits its content', async () => {
    const user = userEvent.setup();
    const { onCreate } = setup();
    await user.click(screen.getByText('Add Skill'));
    const md = '---\nname: from-file\n---\nbody';
    await user.upload(
      screen.getByLabelText('Load SKILL.md file'),
      mdFile(md, 'SKILL.md', 'text/markdown')
    );
    expect(await screen.findByDisplayValue(/name: from-file/)).toBeInTheDocument();
    await user.click(screen.getByText('Create'));
    expect(onCreate).toHaveBeenCalledWith(md);
  });

  it('loading a file while editing replaces the existing content', async () => {
    const user = userEvent.setup();
    const { onUpdate } = setup();
    // Row actions are [status toggle, edit, delete].
    const row = screen.getByText('alpha').closest('tr')!;
    await user.click(within(row).getAllByRole('button')[1]);
    expect(screen.getByLabelText('SKILL.md')).toHaveValue('c');
    const md = '---\nname: alpha\n---\nnew body';
    await user.upload(
      screen.getByLabelText('Load SKILL.md file'),
      mdFile(md, 'alpha.md', 'text/plain')
    );
    await user.click(screen.getByText('Update'));
    expect(onUpdate).toHaveBeenCalledWith('1', { content: md });
  });

  it('rejects a file over 1 MiB without reading it', async () => {
    const user = userEvent.setup();
    setup();
    await user.click(screen.getByText('Add Skill'));
    const big = mdFile('x', 'big.md', 'text/markdown');
    Object.defineProperty(big, 'size', { value: 1024 * 1024 + 1 });
    const text = vi.spyOn(big, 'text');
    await user.upload(screen.getByLabelText('Load SKILL.md file'), big);
    expect(await screen.findByRole('alert')).toHaveTextContent('File too large');
    expect(text).not.toHaveBeenCalled();
    expect(screen.getByLabelText('SKILL.md')).toHaveValue('');
  });

  it('surfaces a read failure instead of failing silently', async () => {
    const user = userEvent.setup();
    setup();
    await user.click(screen.getByText('Add Skill'));
    const bad = Object.assign(new File(['x'], 'gone.md'), {
      text: () => Promise.reject(new DOMException('gone', 'NotReadableError')),
    });
    await user.upload(screen.getByLabelText('Load SKILL.md file'), bad);
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not read file');
  });

  it('drops a read that settles after the modal was reopened on another skill', async () => {
    const user = userEvent.setup();
    setup();
    await user.click(screen.getByText('Add Skill'));
    let resolve!: (v: string) => void;
    const slow = Object.assign(new File(['x'], 'slow.md'), {
      text: () => new Promise<string>((r) => (resolve = r)),
    });
    await user.upload(screen.getByLabelText('Load SKILL.md file'), slow);
    await user.click(screen.getByText('Cancel'));
    const row = screen.getByText('alpha').closest('tr')!;
    await user.click(within(row).getAllByRole('button')[1]);
    await act(async () => resolve('---\nname: stale\n---\n'));
    expect(screen.getByLabelText('SKILL.md')).toHaveValue('c');
  });

  it('offers override buttons for non-overridden admin skills', async () => {
    const user = userEvent.setup();
    const { onOverride } = setup({
      overridableAdmin: [
        { name: 'mr-review', alreadyOverridden: false },
        { name: 'already', alreadyOverridden: true },
      ],
    });
    expect(screen.getByText('mr-review')).toBeInTheDocument();
    expect(screen.queryByText('already')).not.toBeInTheDocument(); // already overridden → hidden
    await user.click(screen.getByText('mr-review'));
    expect(onOverride).toHaveBeenCalledWith('mr-review');
  });
});
