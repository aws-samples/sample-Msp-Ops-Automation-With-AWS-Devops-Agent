import React, { useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Autosuggest from '@cloudscape-design/components/autosuggest';

interface SampleQuestionsProps {
  onQuestionClick: (question: string) => void;
}

export interface QuestionCategory {
  title: string;
  questions: string[];
}

export const SAMPLE_QUESTION_CATEGORIES: QuestionCategory[] = [
  {
    title: 'Supervisor (Multi-Service)',
    questions: [
      'Show me security findings that might impact costs',
      'What performance issues are driving up my spending?',
      'Give me a complete AWS environment health check',
    ],
  },
  {
    title: 'Cost Explorer',
    questions: [
      "What's my AWS spending over the last 4 months?",
      'Show me cost trends for the past 6 months',
      'What are my top cost optimization opportunities?',
      'Year to date costs by service',
    ],
  },
  {
    title: 'Security Hub',
    questions: [
      'Show me critical security findings',
      "What's my compliance status for AWS FSBP?",
      'Security recommendations prioritized by impact',
    ],
  },
  {
    title: 'Trusted Advisor',
    questions: [
      'Show me Trusted Advisor recommendations',
      'What are my Trusted Advisor check results?',
      'Give me Trusted Advisor insights by category',
    ],
  },
  {
    title: 'CloudWatch',
    questions: [
      'Do I have any active alarms?',
      'Show me my log groups',
      'Health status of my EC2 instances',
    ],
  },
  {
    title: 'Knowledge Base',
    questions: [
      'How to troubleshoot high CPU for EC2?',
      'Steps to resolve memory issues',
      'How to fix API Gateway 4xx errors?',
    ],
  },
  {
    title: 'DevOps Agent',
    questions: [
      'Show me investigations for this customer',
      'Show me Ops-Backlog recommendations',
      'Run an investigation on a recent issue',
      'Show me the application topology',
      'What proactive recommendations does the DevOps Agent have?',
      'List recent DevOps Agent investigations',
      'Ask the DevOps Agent: what are the dependencies of my workload?',
    ],
  },
  {
    title: 'Jira',
    questions: [
      'Create a bug ticket for login issue',
      'Create task for database optimization',
      'Create security incident ticket for critical findings',
    ],
  },
];

const autosuggestOptions = SAMPLE_QUESTION_CATEGORIES.map((cat) => ({
  label: cat.title,
  options: cat.questions.map((q) => ({ value: q, label: q })),
}));

export function SampleQuestions({ onQuestionClick }: SampleQuestionsProps) {
  const [value, setValue] = useState('');

  return (
    <Container header={<Header variant="h3">Sample questions</Header>}>
      <Autosuggest
        value={value}
        onChange={({ detail }) => setValue(detail.value)}
        onSelect={({ detail }) => {
          if (detail.value) {
            onQuestionClick(detail.value);
            setValue('');
          }
        }}
        options={autosuggestOptions}
        placeholder="Search sample questions..."
        empty="No matching questions"
        filteringType="auto"
        enteredTextLabel={(v) => `Use: "${v}"`}
      />
    </Container>
  );
}
