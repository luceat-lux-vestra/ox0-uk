# frozen_string_literal: true

# Parse workflow structure without loading YAML objects. Emit each external
# action/reusable workflow with its immutable SHA and adjacent release tag.
require 'psych'

PIN = %r{\A([a-z0-9][a-z0-9-]*/[a-z0-9_.-]+)(?:/[a-z0-9_./-]+)?@([0-9a-f]{40})\z}i
TAG = /\A\s*#\s+(\S+)\s*\z/i
MOVING_VERSION_ALIAS = /\Av?\d+(?:\.\d+)?\z/i
DOCKER_PIN = %r{\Adocker://\S+@sha256:[0-9a-f]{64}\z}

def mapping(node, path)
  raise "#{path}: expected a YAML mapping" unless node.is_a?(Psych::Nodes::Mapping)

  result = {}
  node.children.each_slice(2) do |key, value|
    unless key.is_a?(Psych::Nodes::Scalar) && key.value != '<<' && !result.key?(key.value)
      raise "#{path}:#{key.start_line + 1}: invalid or duplicate YAML mapping key"
    end

    result[key.value] = value
  end
  result
end

def read_pin(node, path, lines)
  raise "#{path}:#{node.start_line + 1}: uses must be a scalar" unless node.is_a?(Psych::Nodes::Scalar)

  ref = node.value
  return if ref.start_with?('./') || DOCKER_PIN.match?(ref)

  location = "#{path}:#{node.start_line + 1}"
  match = PIN.match(ref)
  raise "#{location}: external uses must be pinned to a full commit SHA" unless match
  raise "#{location}: use a single-line pin with an adjacent release tag" unless node.start_line == node.end_line

  # Psych columns count characters, not UTF-8 bytes. Flow-collection closing
  # braces may lie between a scalar and the trailing single-line comment.
  tail = lines.fetch(node.end_line)[node.end_column..]
  tag = TAG.match(tail.sub(/\A(?:\s*[}\]])+/, ''))
  raise "#{location}: missing exact release tag annotation" unless tag
  unless system("git", "check-ref-format", "refs/tags/#{tag[1]}", out: File::NULL, err: File::NULL)
    raise "#{location}: invalid upstream Git tag annotation"
  end
  raise "#{location}: use an exact release tag, not a moving version alias" if MOVING_VERSION_ALIAS.match?(tag[1])

  puts [path, node.start_line + 1, match[1], tag[1], match[2]].join("\t")
end

begin
  ARGV.each do |path|
    source = File.read(path, encoding: 'UTF-8')
    documents = Psych.parse_stream(source, filename: path).children
    raise "#{path}: expected one workflow document" unless documents.length == 1

    root = mapping(documents.fetch(0).root, path)
    jobs = mapping(root.fetch('jobs'), path)
    lines = source.lines
    jobs.each_value do |job|
      fields = mapping(job, path)
      read_pin(fields.fetch('uses'), path, lines) if fields.key?('uses')
      next unless fields.key?('steps')

      steps = fields.fetch('steps')
      raise "#{path}: expected a YAML steps sequence" unless steps.is_a?(Psych::Nodes::Sequence)

      steps.children.each do |step|
        step_fields = mapping(step, path)
        read_pin(step_fields.fetch('uses'), path, lines) if step_fields.key?('uses')
      end
    end
  end
rescue Psych::SyntaxError, KeyError, RuntimeError => e
  warn "FAIL: #{e.message}"
  exit 1
end
