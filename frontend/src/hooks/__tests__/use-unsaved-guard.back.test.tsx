import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { PausedLeaveGuard } from '@/components/builder/PausedLeaveGuard';
import { BuilderDialogs } from '@/components/builder/BuilderDialogs';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { MapResponse } from '@/types/api';
import { useUnsavedGuard } from '../use-unsaved-guard';

function Confirm() {
  const blocker = useUnsavedGuard(true);
  return (
    <ConfirmDialog
      open={blocker.state === 'blocked'}
      onOpenChange={() => blocker.reset?.()}
      title="Unsaved"
      description="Leave?"
      cancelLabel="Stay"
      confirm={{ label: 'Leave', onClick: () => blocker.proceed?.() }}
    />
  );
}

function Builder() {
  const blocker = useUnsavedGuard(true);
  return (
    <BuilderDialogs
      mapData={{ id: 'm1', name: 'Map' } as MapResponse}
      showAddData={false}
      onShowAddDataChange={() => {}}
      onAddDataset={() => {}}
      onDuplicateRendering={() => {}}
      layers={[]}
      isAdding={false}
      showShare={false}
      onShowShareChange={() => {}}
      hasUnsavedChanges
      saveStatus="unsaved"
      showInfo={false}
      onShowInfoChange={() => {}}
      blockerState={blocker.state}
      onBlockerReset={blocker.reset}
      onBlockerProceed={blocker.proceed}
    />
  );
}

// jsdom's history, like a browser's, moves in a later task; a memory router's moves at once.
async function openAndGoBack(editor: React.ReactElement) {
  window.history.replaceState(null, '', '/list');
  const router = createBrowserRouter([
    { path: '/list', element: <p>list page</p> },
    { path: '/editor', element: editor },
  ]);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  await act(() => router.navigate('/editor'));
  act(() => window.history.back());
  await screen.findByRole('alertdialog');
  return router;
}

describe('useUnsavedGuard after browser Back', () => {
  it.each([
    ['a confirm dialog', <Confirm key="c" />],
    ['the builder', <Builder key="b" />],
    ['the paused builder', <PausedLeaveGuard key="p" />],
  ])('Leave in %s goes back', async (_name, editor) => {
    const router = await openAndGoBack(editor);

    await userEvent.click(screen.getByRole('button', { name: /leave/i }));

    expect(await screen.findByText('list page')).toBeInTheDocument();
    router.dispose();
  });

  it('Stay keeps the page and a second Back asks again', async () => {
    const router = await openAndGoBack(<Confirm />);

    await userEvent.click(screen.getByRole('button', { name: 'Stay' }));
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/editor');

    act(() => window.history.back());
    await userEvent.click(await screen.findByRole('button', { name: 'Leave' }));
    expect(await screen.findByText('list page')).toBeInTheDocument();
    router.dispose();
  });
});
