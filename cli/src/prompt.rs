//! Prompt collection for ask/resume. No network or storage.
//! Backend schema/answer validation remains authoritative. Terminal implementations
//! receive display copies and return explicit choices; values sent back retain the
//! original bytes. Nothing is answered or defaulted without the user's choice.
use crate::input::is_blank;
use crate::output::terminal_text;
use crate::wire::{AnswerRequest, AnswerValue, FieldType, PromptField, PromptInstance};
use std::collections::{BTreeMap, HashSet};
use std::ops::ControlFlow;
use uuid::Uuid;

#[derive(Clone, Copy)]
pub struct Limits {
    pub fields: usize,
    pub options_per_field: usize,
    pub text_chars: usize,
}
#[derive(Debug, PartialEq, Eq)]
pub enum CollectError {
    WrongRun,
    InvalidSchema,
    LimitExceeded,
    InvalidAnswer,
    SkipForbidden,
    Terminal,
}
#[derive(Debug, PartialEq, Eq)]
pub enum Collected {
    NeedsInput,
    Interrupted,
    Answer {
        run_id: Uuid,
        instance_id: Uuid,
        answer: AnswerRequest,
    },
}
#[derive(Clone, Debug)]
pub struct PromptView {
    pub title: String,
    pub description: String,
    pub skip_allowed: bool,
    /// Everything that will be asked, so answering or skipping is an informed choice.
    pub fields: Vec<FieldView>,
}
#[derive(Clone, Debug)]
pub struct FieldView {
    pub field_type: FieldType,
    pub label: String,
    pub description: Option<String>,
    pub required: bool,
    /// Display labels and descriptions, never wire values. Indices refer to this order.
    pub options: Vec<(String, Option<String>)>,
    /// Display only. Accepting it requires FieldChoice::UseDefault.
    pub default: Option<String>,
}
#[derive(Debug)]
pub enum PromptChoice {
    Answer,
    Skip,
    Leave,
    Interrupt,
}
#[derive(Debug)]
pub enum FieldChoice {
    Text(String),
    Select(usize),
    MultiSelect(Vec<usize>),
    Checkbox(bool),
    /// Compose text with PromptTerminal::edit, starting from the field's default.
    Edit,
    UseDefault,
    Omit,
    Leave,
    Interrupt,
}
/// Implementations must bound reads using max_text_chars and provide a controlling
/// terminal when stdin carries the question. See prompt_terminal for the real one.
/// Return an error on EOF/output failure, never an implicit default or answer.
pub trait PromptTerminal {
    fn begin(&mut self, prompt: &PromptView) -> Result<PromptChoice, CollectError>;
    fn field(
        &mut self,
        field: &FieldView,
        max_text_chars: usize,
    ) -> Result<FieldChoice, CollectError>;
    /// Compose longer text, starting from the original (unescaped) default.
    fn edit(&mut self, _initial: &str) -> Result<String, CollectError> {
        Err(CollectError::InvalidAnswer)
    }
    /// Report an unusable answer. True asks the same field again.
    fn reject(&mut self, _error: &CollectError) -> bool {
        false
    }
}

fn valid_value(field: &PromptField, value: &AnswerValue, required: bool, limits: Limits) -> bool {
    match (&field.field_type, value) {
        (FieldType::Text, AnswerValue::Text(s)) => {
            s.chars().count() <= limits.text_chars && (!required || !is_blank(s))
        }
        (FieldType::Checkbox, AnswerValue::Boolean(_)) => true,
        (FieldType::Select, AnswerValue::Text(s)) => field.options.iter().any(|o| o.value == *s),
        (FieldType::MultiSelect, AnswerValue::Selections(values)) => {
            (!required || !values.is_empty())
                && values.len() <= field.options.len()
                && values.iter().collect::<HashSet<_>>().len() == values.len()
                && values
                    .iter()
                    .all(|v| field.options.iter().any(|o| o.value == *v))
        }
        _ => false,
    }
}
fn validate(instance: &PromptInstance, limits: Limits) -> Result<(), CollectError> {
    let fields = &instance.prompt.fields;
    if fields.len() > limits.fields {
        return Err(CollectError::LimitExceeded);
    }
    let mut ids = HashSet::new();
    for field in fields {
        if !ids.insert(&field.id) {
            return Err(CollectError::InvalidSchema);
        }
        if field.options.len() > limits.options_per_field {
            return Err(CollectError::LimitExceeded);
        }
        let values: HashSet<_> = field.options.iter().map(|o| &o.value).collect();
        let selection = matches!(field.field_type, FieldType::Select | FieldType::MultiSelect);
        if values.len() != field.options.len() || selection == values.is_empty() {
            return Err(CollectError::InvalidSchema);
        }
        if field
            .default
            .as_ref()
            .is_some_and(|v| !valid_value(field, v, false, limits))
        {
            return Err(CollectError::InvalidSchema);
        }
    }
    Ok(())
}
fn view(field: &PromptField) -> FieldView {
    let label = |value: &String| {
        let option = field.options.iter().find(|o| o.value == *value);
        option.map_or(value, |o| &o.label).clone()
    };
    let default = field.default.as_ref().map(|value| match value {
        AnswerValue::Text(value) => label(value),
        AnswerValue::Boolean(yes) => if *yes { "yes" } else { "no" }.to_owned(),
        AnswerValue::Selections(values) if values.is_empty() => "none".to_owned(),
        AnswerValue::Selections(values) => values.iter().map(label).collect::<Vec<_>>().join(", "),
    });
    FieldView {
        field_type: field.field_type.clone(),
        label: terminal_text(&field.label),
        description: field.description.as_deref().map(terminal_text),
        required: field.required,
        options: field
            .options
            .iter()
            .map(|o| {
                (
                    terminal_text(&o.label),
                    o.description.as_deref().map(terminal_text),
                )
            })
            .collect(),
        default: default.as_deref().map(terminal_text),
    }
}
/// One field's answer, None when it was left out, or a reason to stop asking.
fn answer(
    field: &PromptField,
    limits: Limits,
    terminal: &mut impl PromptTerminal,
) -> Result<ControlFlow<Collected, Option<AnswerValue>>, CollectError> {
    let value = match terminal.field(&view(field), limits.text_chars)? {
        FieldChoice::Leave => return Ok(ControlFlow::Break(Collected::NeedsInput)),
        FieldChoice::Interrupt => return Ok(ControlFlow::Break(Collected::Interrupted)),
        FieldChoice::Omit => {
            if field.required {
                return Err(CollectError::InvalidAnswer);
            }
            return Ok(ControlFlow::Continue(None));
        }
        FieldChoice::UseDefault => field.default.clone().ok_or(CollectError::InvalidAnswer)?,
        FieldChoice::Edit => AnswerValue::Text(terminal.edit(match &field.default {
            Some(AnswerValue::Text(text)) => text,
            _ => "",
        })?),
        FieldChoice::Text(s) => {
            if field.field_type != FieldType::Text {
                return Err(CollectError::InvalidAnswer);
            }
            AnswerValue::Text(s)
        }
        FieldChoice::Checkbox(b) => AnswerValue::Boolean(b),
        FieldChoice::Select(i) => {
            if field.field_type != FieldType::Select {
                return Err(CollectError::InvalidAnswer);
            }
            let option = field.options.get(i).ok_or(CollectError::InvalidAnswer)?;
            AnswerValue::Text(option.value.clone())
        }
        FieldChoice::MultiSelect(indices) => {
            if field.field_type != FieldType::MultiSelect || indices.len() > field.options.len() {
                return Err(CollectError::InvalidAnswer);
            }
            let values = indices.into_iter().map(|i| {
                let option = field.options.get(i).ok_or(CollectError::InvalidAnswer)?;
                Ok(option.value.clone())
            });
            AnswerValue::Selections(values.collect::<Result<_, _>>()?)
        }
    };
    if !valid_value(field, &value, field.required, limits) {
        return Err(CollectError::InvalidAnswer);
    }
    Ok(ControlFlow::Continue(Some(value)))
}
/// Ask for each field in order. An unusable answer is asked again only if the
/// terminal agrees; otherwise it is an error. Partial answers are discarded on detach.
pub fn collect(
    expected_run: Uuid,
    instance: &PromptInstance,
    can_prompt: bool,
    limits: Limits,
    terminal: &mut impl PromptTerminal,
) -> Result<Collected, CollectError> {
    if instance.run_id != expected_run {
        return Err(CollectError::WrongRun);
    }
    if !can_prompt {
        return Ok(Collected::NeedsInput);
    }
    validate(instance, limits)?;
    let prompt = &instance.prompt;
    match terminal.begin(&PromptView {
        title: terminal_text(&prompt.title),
        description: terminal_text(&prompt.description),
        skip_allowed: prompt.skip_allowed,
        fields: prompt.fields.iter().map(view).collect(),
    })? {
        PromptChoice::Skip => {
            if !prompt.skip_allowed {
                return Err(CollectError::SkipForbidden);
            }
            return Ok(Collected::Answer {
                run_id: expected_run,
                instance_id: instance.instance_id,
                answer: AnswerRequest {
                    responses: BTreeMap::new(),
                    skipped: true,
                },
            });
        }
        PromptChoice::Leave => return Ok(Collected::NeedsInput),
        PromptChoice::Interrupt => return Ok(Collected::Interrupted),
        PromptChoice::Answer => {}
    }
    let mut responses = BTreeMap::new();
    for field in &prompt.fields {
        let value = loop {
            match answer(field, limits, terminal) {
                Err(error) if error != CollectError::Terminal && terminal.reject(&error) => {}
                result => break result?,
            }
        };
        match value {
            ControlFlow::Break(left) => return Ok(left),
            ControlFlow::Continue(Some(value)) => {
                responses.insert(field.id.as_str().to_owned(), value);
            }
            ControlFlow::Continue(None) => {}
        }
    }
    Ok(Collected::Answer {
        run_id: expected_run,
        instance_id: instance.instance_id,
        answer: AnswerRequest {
            responses,
            skipped: false,
        },
    })
}
