// Local Data Hub — local API reference renderer (no framework, no external requests).
(function () {
  'use strict';

  var METHODS = ['get', 'post', 'put', 'patch', 'delete'];
  var statusEl = document.getElementById('status');
  var contentEl = document.getElementById('content');
  var tagListEl = document.getElementById('tag-list');

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function resolveRef(schema, spec, depth) {
    if (!schema || typeof schema !== 'object') return schema;
    if (depth > 8) return schema;
    if (schema.$ref && typeof schema.$ref === 'string' && schema.$ref.indexOf('#/') === 0) {
      var parts = schema.$ref.slice(2).split('/');
      var current = spec;
      for (var i = 0; i < parts.length; i += 1) {
        if (current == null) return schema;
        current = current[parts[i]];
      }
      return resolveRef(current, spec, depth + 1);
    }
    if (schema.allOf && Array.isArray(schema.allOf) && schema.allOf.length === 1) {
      return resolveRef(schema.allOf[0], spec, depth + 1);
    }
    return schema;
  }

  function typeLabel(schema, spec) {
    if (!schema) return 'any';
    var resolved = resolveRef(schema, spec, 0);
    if (!resolved) return 'any';
    if (resolved.anyOf) return resolved.anyOf.map(function (s) { return typeLabel(s, spec); }).join(' | ');
    if (resolved.oneOf) return resolved.oneOf.map(function (s) { return typeLabel(s, spec); }).join(' | ');
    if (resolved.enum) return 'enum(' + resolved.enum.join(', ') + ')';
    var type = resolved.type || (resolved.properties ? 'object' : resolved.items ? 'array' : 'any');
    if (type === 'array' && resolved.items) return typeLabel(resolved.items, spec) + '[]';
    if (resolved.format) return type + ' (' + resolved.format + ')';
    return type;
  }

  function schemaSummary(schema, spec) {
    var resolved = resolveRef(schema, spec, 0);
    if (!resolved) return '';
    if (resolved.type === 'object' && resolved.properties) {
      var lines = [];
      var required = Array.isArray(resolved.required) ? resolved.required : [];
      var keys = Object.keys(resolved.properties).sort();
      for (var i = 0; i < keys.length; i += 1) {
        var key = keys[i];
        var prop = resolved.properties[key];
        var optional = required.indexOf(key) === -1;
        var desc = prop && prop.description ? ' // ' + prop.description : '';
        lines.push(key + (optional ? '?' : '') + ': ' + typeLabel(prop, spec) + desc);
      }
      return lines.join('\n');
    }
    if (resolved.type === 'array' && resolved.items) {
      return '[\n  ' + schemaSummary(resolved.items, spec).split('\n').join('\n  ') + '\n]';
    }
    if (resolved.example !== undefined) return JSON.stringify(resolved.example, null, 2);
    return typeLabel(resolved, spec);
  }

  function renderParams(container, op, spec) {
    var params = (op.parameters || []).slice();
    if (op.requestBody && op.requestBody.content) {
      var keys = Object.keys(op.requestBody.content);
      var bodySchema = keys.length ? op.requestBody.content[keys[0]].schema : null;
      var resolved = resolveRef(bodySchema, spec, 0);
      params.push({
        name: '__body__',
        _requestBody: true,
        in: 'body',
        required: op.requestBody.required,
        description: op.requestBody.description || (keys.length ? keys.join(', ') : ''),
        schema: resolved,
      });
    }
    if (!params.length) return;
    container.appendChild(el('h4', null, 'Parameters & request body'));
    var table = el('table', 'param-table');
    var thead = document.createElement('thead');
    var headRow = document.createElement('tr');
    ['Name', 'In', 'Type', 'Required', 'Description'].forEach(function (label) {
      headRow.appendChild(el('th', null, label));
    });
    thead.appendChild(headRow);
    table.appendChild(thead);
    var tbody = document.createElement('tbody');
    params.forEach(function (param) {
      var row = document.createElement('tr');
      var name = param._requestBody ? 'Request body' : param.name;
      row.appendChild(el('td', 'mono', name));
      row.appendChild(el('td', null, param.in));
      row.appendChild(el('td', 'mono', typeLabel(param.schema, spec)));
      row.appendChild(el('td', null, param.required ? 'yes' : 'no'));
      row.appendChild(el('td', null, param.description || ''));
      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    container.appendChild(table);

    if (op.requestBody && op.requestBody.content) {
      var contentTypes = Object.keys(op.requestBody.content);
      if (contentTypes.length) {
        var media = op.requestBody.content[contentTypes[0]];
        var example = schemaSummary(media.schema, spec);
        if (example) {
          container.appendChild(el('h4', null, 'Body shape'));
          container.appendChild(el('pre', null, example));
        }
      }
    }
  }

  function renderResponses(container, op, spec) {
    var responses = op.responses || {};
    var codes = Object.keys(responses);
    if (!codes.length) return;
    container.appendChild(el('h4', null, 'Responses'));
    var table = el('table', 'param-table');
    var thead = document.createElement('thead');
    var headRow = document.createElement('tr');
    ['Status', 'Description', 'Schema'].forEach(function (label) { headRow.appendChild(el('th', null, label)); });
    thead.appendChild(headRow);
    table.appendChild(thead);
    var tbody = document.createElement('tbody');
    codes.forEach(function (code) {
      var response = resolveRef(responses[code], spec, 0) || {};
      var row = document.createElement('tr');
      row.appendChild(el('td', 'mono', code));
      row.appendChild(el('td', null, response.description || ''));
      var schemaText = '';
      if (response.content) {
        var types = Object.keys(response.content);
        if (types.length && response.content[types[0]].schema) {
          var summary = schemaSummary(response.content[types[0]].schema, spec);
          schemaText = summary.length > 600 ? summary.slice(0, 600) + ' …' : summary;
        }
      }
      row.appendChild(el('td', 'mono', schemaText || '—'));
      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    container.appendChild(table);
  }

  function render(spec) {
    var paths = spec.paths || {};
    var groups = new Map();
    Object.keys(paths).sort().forEach(function (path) {
      var pathItem = paths[path] || {};
      METHODS.forEach(function (method) {
        var op = pathItem[method];
        if (!op) return;
        var tags = Array.isArray(op.tags) && op.tags.length ? op.tags : ['default'];
        tags.forEach(function (tag) {
          if (!groups.has(tag)) groups.set(tag, []);
          groups.get(tag).push({ path: path, method: method, op: op });
        });
      });
    });

    if (!groups.size) {
      contentEl.appendChild(el('div', 'status', 'The OpenAPI document contains no operations.'));
      return;
    }

    groups.forEach(function (operations, tag) {
      var anchor = 'tag-' + tag.toLowerCase().replace(/[^a-z0-9]+/g, '-');
      var navLink = el('a');
      navLink.href = '#' + anchor;
      navLink.appendChild(el('span', null, tag));
      navLink.appendChild(el('span', 'count', operations.length));
      var li = document.createElement('li');
      li.appendChild(navLink);
      tagListEl.appendChild(li);

      var section = el('section', 'group');
      section.id = anchor;
      section.appendChild(el('h2', null, tag));
      var firstDesc = operations[0].op.tags && operations[0].op.description ? '' : '';
      if (firstDesc) section.appendChild(el('p', 'group-desc', firstDesc));

      operations.forEach(function (entry) {
        var op = entry.op;
        var details = el('details', 'op');
        var summary = document.createElement('summary');
        summary.appendChild(el('span', 'method method-' + entry.method, entry.method.toUpperCase()));
        summary.appendChild(el('span', 'path', entry.path));
        if (op.summary) summary.appendChild(el('span', 'summary', op.summary));
        details.appendChild(summary);

        var body = el('div', 'op-body');
        if (op.summary) body.appendChild(el('p', null, op.summary));
        if (op.description) body.appendChild(el('p', null, op.description));
        renderParams(body, op, spec);
        renderResponses(body, op, spec);
        var security = op.security === undefined ? spec.security : op.security;
        if (Array.isArray(security) && security.length) {
          var names = [];
          security.forEach(function (requirement) {
            Object.keys(requirement).forEach(function (key) {
              var schemes = (spec.components && spec.components.securitySchemes) || {};
              var scheme = schemes[key] || {};
              names.push((scheme.type || 'security') + ':' + key);
            });
          });
          if (names.length) body.appendChild(el('p', 'note', 'Security: ' + names.join(', ')));
        }
        details.appendChild(body);
        section.appendChild(details);
      });
      contentEl.appendChild(section);
    });
  }

  fetch('/api/openapi.json', { credentials: 'same-origin', headers: { Accept: 'application/json' } })
    .then(function (response) {
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return response.json();
    })
    .then(function (spec) {
      statusEl.style.display = 'none';
      render(spec);
    })
    .catch(function (error) {
      statusEl.className = 'status error';
      statusEl.textContent = 'Could not load /api/openapi.json (' + error.message + '). Check that the API is running.';
    });
})();
