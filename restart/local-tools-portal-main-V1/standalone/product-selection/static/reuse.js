'use strict';
// Shared by the editor and Node checks. Product identities and photos never transfer.
const productReuse = (() => {
  const groups = {
    basics: ['name_zh', 'name_en', 'category'],
    specs: ['capacity', 'dimensions', 'materials_zh', 'materials_en'],
    copy: ['description_zh', 'description_en', 'features_zh', 'features_en']
  };
  function apply(target, source, selected = Object.keys(groups), replace = false) {
    const result = {...target};
    for (const group of selected) for (const field of groups[group] || []) {
      const value = source[field] || '';
      if (value.trim() && (replace || !String(result[field] || '').trim())) result[field] = value;
    }
    return result;
  }
  function duplicate(source) {
    return {...apply({}, source), series_id: source.series_id || '', keycode: '', color_zh: '', color_en: '', photos: [], status: 'draft', notes: ''};
  }
  return {groups, apply, duplicate};
})();
if (typeof module !== 'undefined') module.exports = productReuse;
