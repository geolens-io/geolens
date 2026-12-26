import { useTranslation } from 'react-i18next';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

interface RoleSelectProps {
  id?: string;
  value: string;
  onChange: (value: string) => void;
  /** The list was opened. Picking the value already shown fires no `onChange`. */
  onOpen?: () => void;
  disabled?: boolean;
}

// Routed through ui/select for the 44px coarse-pointer target treatment and
// the app's themed dropdown.
export function RoleSelect({ id, value, onChange, onOpen, disabled }: RoleSelectProps) {
  const { t } = useTranslation('admin');

  return (
    <Select value={value} onValueChange={onChange} onOpenChange={(open) => { if (open) onOpen?.(); }} disabled={disabled}>
      <SelectTrigger id={id} className="w-full">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="viewer">{t('roles.viewer')}</SelectItem>
        <SelectItem value="editor">{t('roles.editor')}</SelectItem>
        <SelectItem value="admin">{t('roles.admin')}</SelectItem>
      </SelectContent>
    </Select>
  );
}
