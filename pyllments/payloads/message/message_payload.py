from __future__ import annotations

from typing import Literal, TYPE_CHECKING

from pyllments.base.component_base import Component
from pyllments.base.payload_base import Payload
from pyllments.payloads.message.message_model import MessageModel

if TYPE_CHECKING:
    import panel as pn


class MessagePayload(Payload):
        
    def __init__(self, **params):
        super().__init__(**params)
        self.model = MessageModel(**params)

    def without_reasoning(self) -> MessagePayload:
        """A finished copy of this message with no reasoning: how an earlier turn is shown."""
        model = self.model
        return MessagePayload(
            role=model.role,
            content=model.content,
            parts=[dict(part) for part in model.parts] if model.parts else None,
            tool_calls=[dict(call) for call in model.tool_calls],
            tool_call_id=model.tool_call_id,
            tool_name=model.tool_name,
            timestamp=model.timestamp,
            usage=model.usage,
            tokens=model.tokens,
            tokens_source=model.tokens_source,
            model_name=model.model_name,
            lifetime=model.lifetime,
            band=model.band,
            mode='atomic',
        )

    def with_parts(self, parts: list[dict] | None) -> MessagePayload:
        """A finished copy of this message with other parts and the same text view."""
        model = self.model
        copy = MessagePayload(
            role=model.role,
            content=model.content,
            parts=parts,
            tool_calls=[dict(call) for call in model.tool_calls],
            tool_call_id=model.tool_call_id,
            tool_name=model.tool_name,
            timestamp=model.timestamp,
            usage=model.usage,
            tokens=model.tokens,
            tokens_source=model.tokens_source,
            model_name=model.model_name,
            reasoning=model.reasoning,
            lifetime=model.lifetime,
            band=model.band,
            mode='atomic',
        )
        return copy

    @property
    def finished(self) -> bool:
        """A streamed reply read to its end, or an atomic message with nothing left to await."""
        model = self.model
        if model.mode == 'stream':
            return bool(model.streamed or model.ready or model.cancelled)
        return model.message_coroutine is None

    def finish(self) -> MessagePayload:
        """Seal this finished message so its model cannot be mutated further (G1)."""
        if not self.finished:
            raise ValueError("Cannot finish an unfinished MessagePayload")
        model = self.model
        if not model.is_sealed:
            if model.tokens is None:
                model._set_finished_tokens()
            if not model.ready:
                model.ready = True
            model.seal()
        return self


    @Component.view
    def create_static_view(
        self,
        user_markdown_css: list = [],
        user_row_css: list = [],
        assistant_markdown_css: list = [],
        assistant_row_css: list = [],
        role_css: list = [],
        show_role: bool = True,
        sizing_mode: Literal['fixed', 'stretch_width', 'stretch_height', 'stretch_both'] = 'stretch_width'
        ) -> pn.Row:
        """Creates a message container"""

        match self.model.role:
            case 'user':
                markdown_css = user_markdown_css
                row_css = user_row_css
                role_str = 'User'
            case 'assistant':
                markdown_css = assistant_markdown_css
                row_css = assistant_row_css
                role_str = 'Assistant'
            case 'system':
                markdown_css = user_markdown_css
                row_css = user_row_css
                role_str = 'System'
            case _:  # Handle other roles
                markdown_css = user_markdown_css
                row_css = user_row_css
                role_str = self.model.role.capitalize()

        markdown = pn.pane.Markdown(
            self.model.content,  # Use local variable with null check
            stylesheets=markdown_css)

        def _update_message_view(event):
            view[0].object = event.new if event.new is not None else ""
            
        self.watch(self.model, 'content', _update_message_view)
        
        if show_role:
            role_md = pn.pane.Markdown(role_str, stylesheets=role_css)
            view = pn.Row(markdown, role_md, stylesheets=row_css)
        else:
            view = pn.Row(markdown, stylesheets=row_css)
        return view

    @Component.view
    def create_collapsible_view(
        self,
        markdown_css: list = [],
        user_row_css: list = [],
        assistant_row_css: list = [],
        role_css: list = [],
        button_css: list = [],
        show_role: bool = True,
        truncation_length: int = 65,
        sizing_mode = 'stretch_width'
        ) -> pn.Row:
        """Creates a message container"""

        match self.model.role:
            case 'user':
                row_css = user_row_css
                role_str = 'User'
            case 'assistant':
                row_css = assistant_row_css
                role_str = 'Assistant'
            case 'system':
                row_css = user_row_css
                role_str = 'System'
            case _:  # Handle other roles
                row_css = user_row_css
                role_str = self.model.role.capitalize()

        expand_button = pn.widgets.Toggle(
            icon='plus',
            icon_size='1.1em',
            button_type='primary',
            button_style='outline',
            stylesheets=button_css)

        markdown = pn.pane.Markdown(
            self.model.content if len(self.model.content) <= truncation_length 
            else f"{self.model.content[:truncation_length]}...",  # Add ellipsis to show truncation
            stylesheets=markdown_css)
 
        def _update_message_view(event):
            current_content = self.model.content
            if not current_content:
                return
                
            if expand_button.value:
                # Show full content if expanded
                markdown.object = current_content
            else:
                # Show beginning of content with ellipsis if needed
                markdown.object = (current_content if len(current_content) <= truncation_length 
                                else f"{current_content[:truncation_length]}...")

        self.watch(self.model, 'content', _update_message_view)

        def toggle_visibility(event):
            if event.new:  # If the toggle is activated
                expand_button.icon = 'minus'
                markdown.object = self.model.content
            else:  # If the toggle is deactivated
                expand_button.icon = 'plus'
                markdown.object = (self.model.content if len(self.model.content) <= truncation_length 
                                 else f"{self.model.content[:truncation_length]}...")
        expand_button.param.watch(toggle_visibility, 'value')

        row_args = [expand_button, markdown]
        if show_role:
            role_md = pn.pane.Markdown(
                role_str, stylesheets=role_css)
            row_args.append(role_md)
        view = pn.Row(
            *row_args, stylesheets=row_css,
            sizing_mode='stretch_width')    
        return view 