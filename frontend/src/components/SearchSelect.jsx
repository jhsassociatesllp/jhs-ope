import React, { useState } from 'react';

/** A dropdown you can type into: the list is narrowed to options containing the typed text.
 *  options: [{ value, label }]. value '' means "all". Only a picked option changes the filter. */
export default function SearchSelect({ label, value, onChange, options, allLabel }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState('');
  const [active, setActive] = useState(0);

  const needle = text.trim().toLowerCase();
  const matches = needle ? options.filter((o) => o.label.toLowerCase().includes(needle)) : options;
  const list = needle ? matches : [{ value: '', label: allLabel }, ...matches];
  const selected = options.find((o) => o.value === value);

  const close = () => { setOpen(false); setText(''); setActive(0); };
  const pick = (v) => { onChange(v); close(); };
  const onKeyDown = (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      setOpen(true);
      setActive((i) => Math.max(0, Math.min(list.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1))));
    } else if (e.key === 'Enter') {
      e.preventDefault();
      if (open && list[active]) pick(list[active].value);
    } else if (e.key === 'Escape') {
      close();
    }
  };

  return (
    <label className="opr-field opr-grow opr-search">
      <span>{label}</span>
      <input
        type="text"
        role="combobox"
        aria-expanded={open}
        autoComplete="off"
        value={open ? text : (selected ? selected.label : '')}
        placeholder={open ? 'Type to search…' : allLabel}
        onFocus={() => setOpen(true)}
        onClick={() => setOpen(true)}
        onBlur={close}
        onChange={(e) => { setText(e.target.value); setOpen(true); setActive(0); }}
        onKeyDown={onKeyDown}
      />
      {open && (
        <div className="opr-search-list" role="listbox">
          {list.map((o, i) => (
            <div
              key={o.value || '__all__'}
              role="option"
              aria-selected={o.value === value}
              className={i === active ? 'opr-search-item opr-search-active' : 'opr-search-item'}
              ref={i === active ? (el) => el && el.scrollIntoView({ block: 'nearest' }) : null}
              onMouseDown={(e) => { e.preventDefault(); pick(o.value); }}
              onClick={(e) => e.preventDefault()}
            >
              {o.label}
            </div>
          ))}
          {list.length === 0 && <div className="opr-search-item opr-muted">No match found</div>}
        </div>
      )}
    </label>
  );
}
