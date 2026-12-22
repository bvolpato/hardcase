import { useMutation } from '@tanstack/react-query';
import { useState, type FormEvent } from 'react';
import { api } from '../../api/client';
import type { Pricing } from '../../api/types';
import { Button } from '../../components/ui/Button';
import { Disclosure } from '../../components/ui/Content';
import { Dialog } from '../../components/ui/Dialog';
import { Notice } from '../../components/ui/Feedback';
import { FieldGroup, FormError, TextArea, TextInput } from '../../components/ui/Field';
import { useToast } from '../../components/ui/Toast';
import { useRefresh } from '../../hooks/queries';
import { finiteNumber } from '../../lib/format';
import styles from './Costs.module.css';

const RATE_FIELDS = [
  ['input_per_million', 'Uncached input', true],
  ['output_per_million', 'Output', true],
  ['cache_read_per_million', 'Cache read', false],
  ['cache_write_per_million', 'Cache write (5 min / default)', false],
  ['cache_write_1h_per_million', 'Cache write (1 hour)', false],
] as const;

const TIER_FIELDS = [
  ['long_context_threshold', 'Input-token threshold'],
  ['long_context_input_multiplier', 'Input-price multiplier'],
  ['long_context_output_multiplier', 'Output-price multiplier'],
] as const;

type NumericKey = (typeof RATE_FIELDS)[number][0] | (typeof TIER_FIELDS)[number][0];
type Form = Record<'priced_as' | 'provider_id' | 'notes' | NumericKey, string>;

function formFor(price: Pricing, pricedAs: string, providerId: string, notes: string): Form {
  const numbers = Object.fromEntries([...RATE_FIELDS, ...TIER_FIELDS].map(([key]) => [key, String(finiteNumber(price[key]) ?? '')]));
  return { ...(numbers as Record<NumericKey, string>), priced_as: price.priced_as ?? pricedAs, provider_id: price.provider_id ?? providerId, notes };
}

/** Edits the local rates used for estimates. Catalog lookups only fill the form; nothing saves until confirmed. */
export function PricingDialog({ model, pricing, onClose }: { model: string; pricing: Pricing; onClose: () => void }) {
  const notify = useToast();
  const refresh = useRefresh();
  const [draft, setDraft] = useState<Pricing>(pricing);
  const [form, setForm] = useState<Form>(() => formFor(pricing, model, '', pricing.notes ?? ''));
  const [lookupStatus, setLookupStatus] = useState('');
  const set = (key: keyof Form) => (event: { target: { value: string } }) => setForm((current) => ({ ...current, [key]: event.target.value }));

  const lookup = useMutation({
    mutationFn: () => api.lookupPricing(form.priced_as.trim(), form.provider_id.trim() || undefined),
    onMutate: () => setLookupStatus('Looking up catalog rates…'),
    onSuccess: (price) => {
      const provider = form.provider_id.trim();
      setDraft(price);
      setForm(formFor(price, form.priced_as, form.provider_id, price.notes ?? `Rates imported from catalog for ${form.priced_as}${provider ? ` (${provider})` : ''}.`));
      setLookupStatus('Catalog rates loaded into the form. Review them and save to apply this local override.');
    },
    onError: () => setLookupStatus(''),
  });

  const save = useMutation({
    mutationFn: async () => {
      const payload: Pricing = { ...draft, priced_as: form.priced_as.trim(), provider_id: form.provider_id.trim(), source: 'manual', notes: form.notes.trim() };
      for (const [key, , required] of RATE_FIELDS) {
        const value = finiteNumber(form[key]);
        if ((value !== null && value < 0) || (required && value === null)) throw new Error('Input and output prices are required. Every provided rate must be nonnegative.');
        payload[key] = value;
      }
      for (const [key] of TIER_FIELDS) {
        const value = finiteNumber(form[key]);
        if (value === null) {
          delete payload[key];
        } else if (value <= 0 || (key === 'long_context_threshold' && !Number.isInteger(value))) {
          throw new Error('Long-context multipliers must be positive, and the threshold must be a positive integer.');
        } else {
          payload[key] = value;
        }
      }
      return api.savePricing(model, payload);
    },
    onSuccess: async () => {
      await refresh();
      notify('Pricing saved. Estimates refreshed; reported costs are unchanged.');
      onClose();
    },
  });

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!save.isPending) save.mutate();
  };

  return (
    <Dialog
      open
      onOpenChange={(open) => !open && onClose()}
      locked={save.isPending}
      title="Edit model pricing"
      description={`${model} · USD per 1 million tokens`}
      onSubmit={onSubmit}
      footer={
        <>
          <span className={styles.help}>Leave unreported cache rates blank.</span>
          <div className={styles.footerActions}>
            <Button onClick={onClose} disabled={save.isPending}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" icon="check" disabled={save.isPending}>
              {save.isPending ? 'Saving…' : 'Save pricing'}
            </Button>
          </div>
        </>
      }
    >
      <div className={styles.formGrid}>
        <FieldGroup label="Price as model" help="Catalog model name or an alias for manual rates.">
          {(id, describedBy) => <TextInput id={id} aria-describedby={describedBy} value={form.priced_as} onChange={set('priced_as')} required autoComplete="off" />}
        </FieldGroup>
        <FieldGroup label="Provider ID" help="Disambiguates catalog lookups.">
          {(id, describedBy) => <TextInput id={id} aria-describedby={describedBy} value={form.provider_id} onChange={set('provider_id')} placeholder="Optional catalog provider" autoComplete="off" />}
        </FieldGroup>
      </div>
      <div className={styles.lookup}>
        <Button icon="download" disabled={lookup.isPending || !form.priced_as.trim()} onClick={() => lookup.mutate()}>
          Look up catalog rates
        </Button>
        <span className={styles.help} role="status">
          {lookupStatus || 'Preview only. Nothing is saved until you confirm.'}
        </span>
      </div>
      <div className={styles.formGrid}>
        {RATE_FIELDS.map(([key, label, required]) => (
          <FieldGroup key={key} label={`${label} · USD / 1M`}>
            {(id) => <TextInput id={id} type="number" min="0" step="any" value={form[key]} onChange={set(key)} placeholder={required ? 'Required' : 'Unknown'} required={required} />}
          </FieldGroup>
        ))}
      </div>
      <Disclosure summary="Long-context pricing rules (optional)">
        <p className={styles.help}>Thresholds apply per request, not to the run total. Leave blank to disable a rule.</p>
        <div className={styles.formGrid}>
          {TIER_FIELDS.map(([key, label]) => (
            <FieldGroup key={key} label={label}>
              {(id) => (
                <TextInput
                  id={id}
                  type="number"
                  min={key === 'long_context_threshold' ? '1' : '0.000001'}
                  step={key === 'long_context_threshold' ? '1' : 'any'}
                  value={form[key]}
                  onChange={set(key)}
                  placeholder="Not configured"
                />
              )}
            </FieldGroup>
          ))}
        </div>
      </Disclosure>
      <FieldGroup label="Notes">{(id) => <TextArea id={id} rows={3} value={form.notes} onChange={set('notes')} placeholder="Source, assumptions, or a negotiated rate" />}</FieldGroup>
      <Notice tone="info">Saving changes only local estimates for this model. Reported costs, token counts, and evidence stay unchanged.</Notice>
      <FormError>{(save.error ?? lookup.error)?.message}</FormError>
    </Dialog>
  );
}
