package main

// Just enough JSON Schema to validate routine arguments. Manifests are written
// by agents, so both the schema and the args are untrusted; anything this cannot
// check is refused rather than waved through.

import (
	"encoding/json"
	"fmt"
)

func validateArgs(value any, schema map[string]any) (any, error) {
	return validateAt(value, schema, "args")
}

func validateAt(value any, schema map[string]any, path string) (any, error) {
	if schema == nil || len(schema) == 0 {
		return value, nil
	}
	if t, ok := schema["type"]; ok {
		if err := checkType(value, t, path); err != nil {
			return nil, err
		}
	}
	if enum, ok := schema["enum"].([]any); ok {
		found := false
		for _, e := range enum {
			if fmt.Sprint(e) == fmt.Sprint(value) {
				found = true
				break
			}
		}
		if !found {
			return nil, fail("%s: must be one of %v, got %v", path, enum, value)
		}
	}
	if num, ok := toFloat(value); ok {
		if min, ok := toFloat(schema["minimum"]); ok && num < min {
			return nil, fail("%s: %v is below the minimum %v", path, num, min)
		}
		if max, ok := toFloat(schema["maximum"]); ok && num > max {
			return nil, fail("%s: %v is above the maximum %v", path, num, max)
		}
	}
	if obj, ok := value.(map[string]any); ok {
		props, _ := schema["properties"].(map[string]any)
		if req, ok := schema["required"].([]any); ok {
			for _, r := range req {
				key := fmt.Sprint(r)
				if _, present := obj[key]; !present {
					return nil, fail("%s.%s: required by the routine's params_schema and missing", path, key)
				}
			}
		}
		if ap, ok := schema["additionalProperties"].(bool); ok && !ap {
			for key := range obj {
				if _, known := props[key]; !known {
					return nil, fail("%s: unexpected argument %q", path, key)
				}
			}
		}
		out := map[string]any{}
		for k, v := range obj {
			out[k] = v
		}
		for key, rawSub := range props {
			sub, ok := rawSub.(map[string]any)
			if !ok {
				continue
			}
			if v, present := out[key]; present {
				nv, err := validateAt(v, sub, path+"."+key)
				if err != nil {
					return nil, err
				}
				out[key] = nv
			} else if def, has := sub["default"]; has {
				out[key] = def
			}
		}
		return out, nil
	}
	if arr, ok := value.([]any); ok {
		if items, ok := schema["items"].(map[string]any); ok {
			out := make([]any, len(arr))
			for i, v := range arr {
				nv, err := validateAt(v, items, fmt.Sprintf("%s[%d]", path, i))
				if err != nil {
					return nil, err
				}
				out[i] = nv
			}
			return out, nil
		}
	}
	return value, nil
}

func checkType(value any, expected any, path string) error {
	if list, ok := expected.([]any); ok {
		for _, t := range list {
			if checkType(value, t, path) == nil {
				return nil
			}
		}
		return fail("%s: expected one of %v", path, list)
	}
	name := fmt.Sprint(expected)
	ok := false
	switch name {
	case "string":
		_, ok = value.(string)
	case "number":
		_, ok = toFloat(value)
	case "integer":
		if f, isNum := toFloat(value); isNum {
			ok = f == float64(int64(f))
		}
	case "boolean":
		_, ok = value.(bool)
	case "object":
		_, ok = value.(map[string]any)
	case "array":
		_, ok = value.([]any)
	case "null":
		ok = value == nil
	default:
		return fail("%s: unsupported schema type %q", path, name)
	}
	if !ok {
		return fail("%s: expected %s", path, name)
	}
	return nil
}

func toFloat(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case float32:
		return float64(n), true
	case int:
		return float64(n), true
	case int64:
		return float64(n), true
	case json.Number:
		f, err := n.Float64()
		return f, err == nil
	}
	return 0, false
}
