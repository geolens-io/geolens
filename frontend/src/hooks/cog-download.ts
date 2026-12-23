import { createContext, useContext } from 'react';
import { downloadCog } from '@/api/datasets';

export const CogDownloadContext = createContext<typeof downloadCog | null>(null);

export function useCogDownload(): typeof downloadCog {
  return useContext(CogDownloadContext) ?? downloadCog;
}
