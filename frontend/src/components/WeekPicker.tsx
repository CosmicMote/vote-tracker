import type { Week } from "../types";

interface Props {
  weeks: Week[]; // newest first
  value: string;
  onChange: (start: string) => void;
}

const ordinal = (n: number) => {
  const teen = n % 100 >= 11 && n % 100 <= 13;
  return `${n}${teen ? "th" : (["th", "st", "nd", "rd"][n % 10] ?? "th")}`;
};
const firstYear = (congress: number) => 1789 + 2 * (congress - 1);

export default function WeekPicker({ weeks, value, onChange }: Props) {
  const i = weeks.findIndex((w) => w.start === value);
  const older = i >= 0 && i < weeks.length - 1 ? weeks[i + 1] : null;
  const newer = i > 0 ? weeks[i - 1] : null;
  const congresses = [...new Set(weeks.map((w) => w.congress))]; // newest first, like the weeks
  return (
    <div className="week-picker" role="group" aria-label="Week">
      <button className="btn icon" onClick={() => older && onChange(older.start)} disabled={!older} title="Previous week">
        ‹
      </button>
      <select className="select" value={value} onChange={(e) => onChange(e.target.value)} aria-label="Select week">
        {congresses.map((c) => (
          <optgroup key={c} label={`${ordinal(c)} Congress (${firstYear(c)}–${firstYear(c) + 2})`}>
            {weeks
              .filter((w) => w.congress === c)
              .map((w) => (
                <option key={w.start} value={w.start}>
                  {w.label}
                  {w === weeks[0] ? " (last week)" : ""}
                </option>
              ))}
          </optgroup>
        ))}
      </select>
      <button className="btn icon" onClick={() => newer && onChange(newer.start)} disabled={!newer} title="Next week">
        ›
      </button>
    </div>
  );
}
