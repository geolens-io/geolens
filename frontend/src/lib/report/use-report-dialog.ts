import { create } from 'zustand';

// Shared open-state for the "Report a problem" wizard, triggered by the user
// menu item and the floating button shown once errors are captured.
// ReportProblemHost owns the wizard.
interface ReportDialogState {
  open: boolean;
  openedFromFloatingButton: boolean;
  setOpen: (open: boolean, source?: 'floating') => void;
  openReport: () => void;
  closeReport: () => void;
}

export const useReportDialog = create<ReportDialogState>((set, get) => ({
  open: false,
  openedFromFloatingButton: false,
  // Closing keeps the source until the sheet's close autofocus runs.
  setOpen: (open, source) => set(open ? { open, openedFromFloatingButton: source === 'floating' } : { open }),
  openReport: () => get().setOpen(true),
  closeReport: () => get().setOpen(false),
}));
