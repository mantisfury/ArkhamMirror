export interface TemplateField {
  name: string;
  description?: string;
  data_type: string;
  default_value?: unknown;
  required: boolean;
}

function fieldName(field: TemplateField) {
  return `template-value:${field.name}`;
}

export function readTemplateValues(fields: TemplateField[], form: HTMLFormElement) {
  const data = new FormData(form);
  const values = new Map<string, unknown>();
  for (const field of fields) {
    const raw = String(data.get(fieldName(field)) ?? '');
    if (raw === '') {
      if (field.required) throw new Error(`Enter a value for ${field.name}.`);
      continue;
    }
    let value: unknown = raw;
    if (field.data_type === 'boolean') value = raw === 'true';
    if (field.data_type === 'number') {
      value = Number(raw);
      if (!Number.isFinite(value)) throw new Error(`Enter a number for ${field.name}.`);
    }
    if (field.data_type === 'json' || field.data_type === 'list') {
      try {
        value = JSON.parse(raw);
      } catch {
        throw new Error(`Enter valid JSON for ${field.name}.`);
      }
      if (field.data_type === 'list' && !Array.isArray(value)) {
        throw new Error(`Enter a JSON array for ${field.name}.`);
      }
    }
    values.set(field.name, value);
  }
  return Object.fromEntries(values);
}

export function TemplateFields({ fields }: { fields: TemplateField[] }) {
  return fields.map(field => {
    const isJson = field.data_type === 'json' || field.data_type === 'list';
    const defaultValue = field.default_value == null ? '' :
      isJson ? JSON.stringify(field.default_value) : String(field.default_value);
    const props = { name: fieldName(field), className: 'form-input', required: field.required, defaultValue };
    return (
      <div className="form-group" key={field.name}>
        <label>
          {field.name}{field.required && ' *'}
          {field.data_type === 'boolean' ? (
            <select {...props}>
              <option value="">Choose a value</option>
              <option value="true">True</option>
              <option value="false">False</option>
            </select>
          ) : field.data_type === 'text' || isJson ? (
            <textarea {...props} placeholder={field.data_type === 'list' ? 'JSON array' : undefined} />
          ) : (
            <input
              {...props}
              type={['number', 'date', 'email', 'url'].includes(field.data_type) ? field.data_type : 'text'}
              step={field.data_type === 'number' ? 'any' : undefined}
            />
          )}
        </label>
        {field.description && <small>{field.description}</small>}
      </div>
    );
  });
}
