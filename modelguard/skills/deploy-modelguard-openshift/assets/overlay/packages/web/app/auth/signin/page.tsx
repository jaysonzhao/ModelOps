'use client';

import { signIn } from 'next-auth/react';

export default function SignInPage() {
  return (
    <div className="min-h-[60vh] flex items-center justify-center">
      <div className="bg-white rounded-lg border border-gray-200 p-8 max-w-sm w-full text-center">
        <h1 className="text-xl font-bold text-gray-900 mb-2">Sign in to ModelGuard</h1>
        <p className="text-sm text-gray-500 mb-6">Use your OpenShift account to view your projects and manage API keys.</p>
        <button
          onClick={() => signIn('openshift', { callbackUrl: '/' })}
          className="w-full px-4 py-2.5 bg-red-700 text-white rounded-lg text-sm font-medium hover:bg-red-800"
        >
          Sign in with OpenShift
        </button>
      </div>
    </div>
  );
}
